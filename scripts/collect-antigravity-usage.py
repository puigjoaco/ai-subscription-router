#!/usr/bin/env python3
"""Read Antigravity limits with Google's official CLI, as T3 Code does; publish only usage metadata.

The gateway never holds an Antigravity sign-in (Google's terms forbid proxying it).
This runs as the desktop user, copies T3's token into a private home for the CLI,
and never writes or logs the token, the email, project IDs or raw CLI output.
"""
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import select
import shutil
import sqlite3
import subprocess
import tempfile
import time

T3 = Path(os.environ.get('T3CODE_HOME', '').strip() or Path.home() / '.t3')
if not T3.is_absolute():
    raise ValueError('T3CODE_HOME must be an absolute path')
TOOLS = T3 / 'tools/antigravity-acp/linux-x64'
PROFILES = T3 / 'userdata/providers/antigravity'
USAGE_HOME = Path.home() / '.local/state/personal-codex-router/antigravity-usage-home'
SNAPSHOT = Path('/var/lib/personal-codex-router-watch/antigravity.json')
REQUESTS = SNAPSHOT.with_name('antigravity-requests.json')
# Earlier calls went through the gateway and are already in the usage table.
CUTOVER = dt.datetime.fromisoformat('2026-12-08T09:25:47.628947+00:00').timestamp()
REQUEST_DAYS = 7  # The hand-off keeps a week; collect-usage.py imports each call once.
INTERVAL = 600
MIN_INTERVAL = 60
MIN_VERSION = (1, 5, 22)  # First CLI with `usage`.
WINDOWS = {'5h': 5 * 3600, 'weekly': 7 * 86400}
GROUP = re.compile(r'[A-Za-z0-9][A-Za-z0-9 .,&()+/-]{0,63}')


def stamp(value):
    return dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat()


def epoch(value):
    """Seconds since the epoch; an unused bucket's 1970 reset means none."""
    if type(value) not in (int, float):
        try:
            # Go timestamps carry nanoseconds; Python parses at most microseconds.
            parsed = dt.datetime.fromisoformat(re.sub(r'(\.\d{6})\d+', r'\1', value.replace('Z', '+00:00')))
            value = parsed.timestamp() if parsed.tzinfo else None
        except (AttributeError, ValueError, TypeError, OverflowError):
            return None
    return value if value is not None and math.isfinite(value) and value > 0 else None


def parse_usage(payload, requested_at=None):
    """Allowlist `usage --json` output: group name, window, used %, reset."""
    data = payload.get('command') if isinstance(payload, dict) else None
    data = data.get('data') if isinstance(data, dict) else None
    groups = data.get('groups') if isinstance(data, dict) else None
    if not isinstance(groups, list) or payload.get('status') not in (None, 'SUCCESS'):
        raise ValueError('parse')
    windows = []
    for group in groups:
        group = group if isinstance(group, dict) else {}
        name = group.get('name') if isinstance(group.get('name'), str) and GROUP.fullmatch(group['name']) else None
        for bucket in group.get('buckets') if name and isinstance(group.get('buckets'), list) else []:
            bucket = bucket if isinstance(bucket, dict) else {}
            fraction, reset = bucket.get('remaining_fraction'), epoch(bucket.get('reset_time'))
            if fraction is None and reset is not None:
                fraction = 0  # Protobuf JSON omits a zero fraction; a reported reset marks it exhausted.
            if (bucket.get('window') not in WINDOWS or type(fraction) not in (int, float)
                    or not 0 <= fraction <= 1 or any(w['group'] == name and w['window'] == bucket['window'] for w in windows)):
                continue
            # Like T3, ignore a full unused window whose deadline advances with every poll.
            if (fraction == 1 and not bucket.get('description') and requested_at is not None
                    and reset is not None and abs(reset - requested_at - WINDOWS[bucket['window']]) <= 60):
                reset = None
            used = round((1 - fraction) * 100, 2)
            remaining = round(100 - used, 2)
            if 0 < fraction < 1 and used in (0, 100):  # Keep both endpoints exact.
                used, remaining = 100 - fraction * 100, fraction * 100
            windows.append({'group': name, 'window': bucket['window'], 'used': used,
                            'remaining': remaining, 'resets_at': reset})
    if not windows:
        raise ValueError('no_usage_data')
    # Each group's 5-hour window leads its weekly one, as in T3; groups keep the CLI's order.
    order = list(dict.fromkeys(w['group'] for w in windows))
    return sorted(windows, key=lambda w: (order.index(w['group']), list(WINDOWS).index(w['window'])))


def previous_windows(path):
    try:
        raw = json.loads(path.read_text())
        if raw['windows'] == []:
            return [], raw
        return parse_usage({'command': {'data': {'groups': [
            {'name': w['group'], 'buckets': [{'window': w['window'], 'remaining_fraction': w['remaining'] / 100,
                                              'reset_time': w['resets_at']}]}
            for w in raw['windows']]}}}), raw
    except (OSError, ValueError, UnicodeError, TypeError, KeyError, AttributeError):
        return [], {}


def cli():
    """T3's managed CLI from active.json, or an error code."""
    try:
        release = json.loads((TOOLS / 'active.json').read_text())['releaseId']
        folder = TOOLS / 'versions' / release
        if not re.fullmatch(r'[0-9a-f]{16,128}', release) or not (folder / 'antigravity').is_file():
            raise ValueError
        version = json.loads((folder / '.install-complete.json').read_text())['version']
        parts = tuple(int(part) for part in re.fullmatch(r'(\d{1,4})\.(\d{1,4})\.(\d{1,6})', version).groups())
    except (OSError, ValueError, UnicodeError, TypeError, KeyError, AttributeError):
        return None, None, 'cli_missing'
    return folder / 'antigravity', version, None if parts >= MIN_VERSION else 'cli_outdated'


def token_file():
    tokens = [p for p in PROFILES.glob('*/antigravity-acp/antigravity-oauth-token') if p.is_file()]
    return max(tokens, key=lambda p: p.stat().st_mtime) if tokens else None


def selected_profile():
    """Keep a stable binding across renewals without publishing account metadata."""
    try:
        token = token_file()
        if token:
            folder = token.parent.parent
            info = folder.stat()
            try:
                metadata = json.loads(token.read_bytes())
            except (ValueError, RecursionError):
                metadata = None
            owner = metadata.get('id_token_email') if isinstance(metadata, dict) else None
            if isinstance(owner, str) and owner.strip():
                owner = owner.strip().casefold()
            else:
                # For an opaque token, a replacement might be a different user.
                source = token.stat()
                owner = [source.st_ino, source.st_ctime_ns]
            identity = [folder.name, info.st_dev, info.st_ino, owner]
            return token, hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    except FileNotFoundError:
        pass  # Sign-out raced enumeration.
    return None, None


def manual_request():
    # systemd passes the listening socket to timer starts too. Only a queued
    # connection asks for an immediate read. Leave it for FlushPending.
    return (os.getenv('LISTEN_PID') == str(os.getpid()) and os.getenv('LISTEN_FDS') == '1'
            and bool(select.select([3], [], [], 0)[0]))


def run_usage(binary, token):
    """Mirror T3: private HOME with a copy of its token, clean environment, no stdin, 30 s."""
    target = USAGE_HOME / '.gemini/antigravity-cli'
    for folder in (USAGE_HOME.parent, USAGE_HOME, USAGE_HOME / '.gemini', target):
        folder.mkdir(mode=0o700, exist_ok=True)
        folder.chmod(0o700)
    fd, name = tempfile.mkstemp(dir=target)
    with os.fdopen(fd, 'wb') as copy, token.open('rb') as source:
        shutil.copyfileobj(source, copy)
    os.replace(name, target / 'antigravity-oauth-token')
    env = {'PATH': os.environ.get('PATH') or '/usr/local/bin:/usr/bin:/bin', 'HOME': str(USAGE_HOME),
           'AGY_ACP_FORCE_FILE_STORAGE': '1', 'AGY_CLI_DISABLE_AUTO_UPDATE': 'true',
           'SSH_CONNECTION': os.environ.get('SSH_CONNECTION') or '127.0.0.1 0 127.0.0.1 0'}
    try:
        result = subprocess.run([str(binary), 'usage', '--json'], cwd=USAGE_HOME, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    except subprocess.TimeoutExpired:
        raise ValueError('cli_timeout') from None
    if result.returncode != 0 or len(result.stdout) > 1024 * 1024:
        raise ValueError('cli_error')
    try:
        return json.loads(result.stdout)
    except (ValueError, UnicodeError):
        raise ValueError('parse') from None


def publish(path, data):
    fd, name = tempfile.mkstemp(prefix=path.name + '.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as output:
            os.fchmod(output.fileno(), 0o640)
            json.dump(data, output, allow_nan=False)
            output.write('\n')
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def varint(blob, i):
    value = shift = 0
    while True:
        if i >= len(blob):
            raise ValueError
        value |= (blob[i] & 0x7f) << shift
        shift += 7
        i += 1
        if blob[i - 1] < 0x80:
            return value, i


def fields(blob):
    """Protobuf wire format without a schema: {field number: [ints or bytes]}."""
    out, i = {}, 0
    while i < len(blob):
        key, i = varint(blob, i)
        kind = key & 7
        if kind == 0:
            value, i = varint(blob, i)
        elif kind in (1, 5):
            size = 8 if kind == 1 else 4
            value, i = int.from_bytes(blob[i:i + size], 'little'), i + size
        elif kind == 2:
            size, i = varint(blob, i)
            value, i = blob[i:i + size], i + size
        else:
            raise ValueError
        if key >> 3 == 0 or i > len(blob):
            raise ValueError
        out.setdefault(key >> 3, []).append(value)
    return out


def packed(blob):
    values, i = [], 0
    while i < len(blob):
        value, i = varint(blob, i)
        values.append(value)
    return values


def one(message, *path, default=None):
    """The first value at a field path; a path through submessages parses them."""
    for number in path[:-1]:
        message = fields(message.get(number, [b''])[0])
    return message.get(path[-1], [default])[0]


def seconds(message, number):
    """A Timestamp or Duration field as float seconds."""
    return one(message, number, 1, default=0) + one(message, number, 2, default=0) / 1e9


def conversation_requests(path, since):
    """Model calls in one CLI conversation database, reduced to the usage table's fields.

    Mapping confirmed against 1,341 gateway rows (docs/antigravity-usage.md). Only numbers,
    ids and model names are read; prompt and response text is never decoded.
    """
    con = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1)
    try:
        steps = dict(con.execute('SELECT idx, metadata FROM steps WHERE step_type = 15 AND metadata IS NOT NULL'))
        generations = con.execute('SELECT data FROM gen_metadata').fetchall()
    finally:
        con.close()
    records = []
    for (data,) in generations:
        try:
            top = fields(data)
            gen = fields(top[1][0])
            model, usage = gen.get(19, [b''])[0].decode('ascii'), fields(gen.get(4, [b''])[0])
            labels = {one(fields(e), 1, default=b''): one(fields(e), 2, default=b'') for e in gen.get(20, [])}
            request_id = labels.get(b'request_id', b'').decode('ascii')
            # The call's first response step (the one carrying its usage) holds its start time.
            step = next((meta for meta in (fields(steps[i]) for i in packed(top.get(2, [b''])[0]) if i in steps)
                         if 9 in meta), None)
            # Calls without a response (or its step) have no reliable outcome or time; they are skipped.
            if (step is None or 3 not in usage or seconds(step, 1) <= since
                    or not re.fullmatch(r'gemini-[a-z0-9.-]{1,60}', model)
                    or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}-\d{1,9}', request_id)):
                continue
            # T3's model names carry the effort level the CLI shows as "Gemini 4 Neon (XHigh)".
            level = re.search(rb'\(([A-Za-z]{1,10})\)$', gen.get(21, [b''])[0])
            uncached, cached, output = usage.get(2, [0])[0], usage.get(5, [0])[0], usage[3][0]
            records.append({
                'timestamp': dt.datetime.fromtimestamp(one(step, 1, 1), dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')
                             + '.%09dZ' % one(step, 1, 2, default=0),
                'provider': 'antigravity', 'auth_index': 'antigravity', 'failed': False, 'request_id': request_id,
                'model': model + ('-' + level[1].decode().lower() if level else ''),
                'latency_ms': round((seconds(gen, 11) + seconds(gen, 12)) * 1000),
                'tokens': {'input_tokens': uncached + cached, 'cached_tokens': cached, 'cache_read_tokens': cached,
                           'cache_creation_tokens': 0, 'output_tokens': usage.get(10, [0])[0],
                           'reasoning_tokens': usage.get(9, [0])[0], 'total_tokens': uncached + cached + output}})
        except (ValueError, KeyError, TypeError, UnicodeError, OverflowError, OSError):
            continue
    return records


def collect_requests(output=REQUESTS, now=None):
    """Publish the CLI's recent model calls for collect-usage.py, which imports each once by request id."""
    if not PROFILES.is_dir():
        return None
    since = max(CUTOVER, (time.time() if now is None else now) - REQUEST_DAYS * 86400)
    records = []
    for path in sorted(PROFILES.glob('*/antigravity-acp/conversations/*.db')):
        try:
            # A conversation untouched since the window opened has nothing new.
            if max(p.stat().st_mtime for p in (path, path.with_name(path.name + '-wal')) if p.exists()) > since:
                records += conversation_requests(path, since)
        except (OSError, ValueError, sqlite3.Error):
            pass  # Deleted, busy or half-written; the next run reads it again.
    records.sort(key=lambda r: r['timestamp'])
    publish(output, records)
    return records


def collect(snapshot=SNAPSHOT, now=None, run=run_usage, *, manual=False):
    windows, raw = previous_windows(snapshot)
    if not PROFILES.is_dir():
        # Never delete an arbitrary --output file or the independent request feed.
        if (snapshot.name == SNAPSHOT.name and raw.get('status') in ('ok', 'error')
                and 'attempted_at' in raw and 'cli_version' in raw and not snapshot.is_symlink()):
            snapshot.unlink(missing_ok=True)
        return None
    now = time.time() if now is None else now
    token, tag = selected_profile()
    profile_id = raw.get('profile_id')
    same = (tag is not None and tag == raw.get('profile_tag') and isinstance(profile_id, str)
            and re.fullmatch('[0-9a-f]{64}', profile_id) is not None)
    measured = epoch(raw.get('measured_at')) if same else None
    attempted = epoch(raw.get('attempted_at'))
    elapsed = now - attempted if attempted and attempted <= now else INTERVAL
    # A failed check or an unchanged past reset must not create a retry loop.
    reset_due = (attempted and measured and 0 <= now - measured <= 25 * 60
                 and raw.get('status') == 'ok' and not raw.get('error')
                 and any(attempted < w['resets_at'] <= now for w in windows if w['resets_at']))
    if not token or elapsed < MIN_INTERVAL or same and elapsed < INTERVAL and not (manual or reset_due):
        if same:
            return None
        data = dict(status='error', error='not_signed_in' if not token else 'no_usage_data',
                    measured_at=None, attempted_at=stamp(attempted) if attempted else None, cli_version=None, windows=[])
        if data != raw:
            publish(snapshot, data)
        return data
    if not same:
        windows, profile_id = [], secrets.token_hex(32)
    binary, version, error = cli()
    if error is None:
        try:
            windows, measured = parse_usage(run(binary, token), now), now
        except (OSError, ValueError) as exc:
            error = str(exc) if str(exc) in ('cli_timeout', 'cli_error', 'parse', 'no_usage_data') else 'cli_error'
        current = selected_profile()
        if current != (token, tag):
            error = 'no_usage_data' if current[0] else 'not_signed_in'
            windows, measured, tag, profile_id = [], None, None, None
    data = {'status': 'ok' if error is None else 'error', 'error': error,
            'profile_id': profile_id, 'profile_tag': tag, 'measured_at': stamp(measured) if measured else None,
            'attempted_at': stamp(now), 'cli_version': version, 'windows': windows}
    publish(snapshot, data)
    return data


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=SNAPSHOT)
    parser.add_argument('--requests', type=Path, default=REQUESTS)
    args, failed = parser.parse_args(), False
    try:
        if not args.requests.exists() or not 0 <= time.time() - args.requests.stat().st_mtime < INTERVAL:
            collect_requests(args.requests)
    except Exception:
        print('Antigravity requests could not be published')
        failed = True
    try:
        # Also catch manual requests that arrived during a conversation scan.
        collect(args.output, manual=manual_request())
    except Exception:
        print('Antigravity usage snapshot could not be published')
        failed = True
    raise SystemExit(1 if failed else 0)
