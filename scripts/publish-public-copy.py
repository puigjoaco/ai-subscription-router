#!/usr/bin/env python3
"""Publish private origin/main to the public copy when it has moved (hourly user timer).

Exports and checks the source commit, writes the sync message, mirrors the export
into a tool-owned clone of the public copy, commits as github-actions[bot] and
pushes without force. The source checkout's working tree is never changed.
Prints one line per run and notifies the desktop only on failure.
"""
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import site_config

PUBLIC_URL = 'git@github.com:example-user/cliproxy-dashboard.git'
OWNER = 'example-user'
BOT = ('github-actions[bot]', '41898282+github-actions[bot]@users.noreply.github.com')
CACHE = Path.home() / '.cache/personal-codex-router'
CLONE = CACHE / 'public-copy'
SOURCE = re.compile(r'^Source commit: ([0-9a-f]{7,40})\s*$', re.M)
# SSH to github.com sometimes hangs from the desktop; port 443 is the fallback.
FALLBACK = ('-c', 'url.ssh://git@ssh.github.com:443/.insteadOf=git@github.com:')
ENV = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GIT_SSH_COMMAND': 'ssh -o BatchMode=yes -o ConnectTimeout=15'}


class Failure(Exception):
    pass


def published_source(message):
    match = SOURCE.search(message)
    return match[1] if match else None


def needs_publish(head, public_message):
    source = published_source(public_message)
    return not (source and head.startswith(source))


def run(args, label, timeout=120, check=True):
    result = subprocess.run(args, env=ENV, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode:
        # Exit codes only: subprocess output may carry private paths or values.
        raise Failure(f'{label} failed (exit {result.returncode})')
    return result


def git(repo, *args, config=(), **kwargs):
    return run(['git', '-C', str(repo), *config, *map(str, args)], 'git ' + args[0], **kwargs).stdout.strip()


def network(repo, *args):
    try:
        return git(repo, *args, timeout=180)
    except (Failure, subprocess.TimeoutExpired):
        return git(repo, *args, config=FALLBACK, timeout=180)


def publish():
    checkout = Path(site_config.load()['source_checkout'])
    network(checkout, 'fetch', '--quiet', '--no-tags', 'origin', '+refs/heads/main:refs/remotes/origin/main')
    head = git(checkout, 'rev-parse', '--verify', 'refs/remotes/origin/main^{commit}')
    if not (CLONE / '.git').is_dir():
        network(CACHE, 'clone', '--quiet', PUBLIC_URL, CLONE)
    network(CLONE, 'fetch', '--quiet', '--no-tags', 'origin', '+refs/heads/main:refs/remotes/origin/main')
    git(CLONE, 'reset', '--quiet', '--hard', 'refs/remotes/origin/main')
    git(CLONE, 'clean', '-ffdxq')
    if not needs_publish(head, git(CLONE, 'log', '-1', '--format=%B')):
        return f'Public copy up to date with {head[:7]}.'
    with tempfile.TemporaryDirectory(prefix='publish-copy-') as temp:
        temp = Path(temp)
        source, export, message = temp / 'source', temp / 'export', temp / 'message.txt'
        # Run the exporter and sync-message code from the published commit itself.
        git(checkout, 'worktree', 'add', '--quiet', '--detach', source, head)
        try:
            for args in (['export-public.py', '--out', export], ['export-public.py', '--check', export],
                         ['import-public-pr.py', 'sync-message', '--source-sha', head, '--public-repo', CLONE,
                          '--owner-login', OWNER, '--output', message]):
                run([sys.executable, str(source / 'scripts' / args[0]), *map(str, args[1:])],
                    f'{args[0]} {args[1]}', timeout=600)
        finally:
            git(checkout, 'worktree', 'remove', '--force', source, check=False)
        run(['rsync', '-a', '--delete', '--exclude=/.git/', f'{export}/', f'{CLONE}/'], 'rsync', timeout=300)
        git(CLONE, 'add', '--all', '--force')
        if run(['git', '-C', str(CLONE), 'diff', '--cached', '--quiet'], 'git diff', check=False).returncode == 0:
            return f'Public copy already matches {head[:7]}; nothing to publish.'
        git(CLONE, 'commit', '--quiet', '-F', message,
            config=('-c', 'user.name=' + BOT[0], '-c', 'user.email=' + BOT[1], '-c', 'commit.gpgsign=false'))
        network(CLONE, 'push', '--quiet', 'origin', 'HEAD:main')
        return f'Published {head[:7]} as public {git(CLONE, "rev-parse", "--short", "HEAD")}.'


def notify(error):
    try:
        return subprocess.run([
            '/usr/bin/gdbus', 'call', '--session', '--dest', 'org.freedesktop.Notifications',
            '--object-path', '/org/freedesktop/Notifications',
            '--method', 'org.freedesktop.Notifications.Notify',
            json.dumps('Personal Router'), '0', json.dumps(''), json.dumps('Public copy publish failed'),
            json.dumps(error + '. See journalctl --user -u personal-codex-router-publish-copy'), '[]',
            "{'urgency': <byte 1>}", '15000'], capture_output=True, timeout=10, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def main():
    CACHE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(CACHE / '.publish-copy.lock', 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('A public copy publish is already running.')
            return 0
        try:
            print(publish())
            return 0
        except (Failure, OSError, KeyError, RuntimeError, subprocess.TimeoutExpired) as error:
            text = str(error) if isinstance(error, Failure) else type(error).__name__
            print(f'Public copy publish failed: {text}', file=sys.stderr)
            if not notify(text):
                print('Desktop notification unavailable.', file=sys.stderr)
            return 1


if __name__ == '__main__':
    os.umask(0o077)
    raise SystemExit(main())
