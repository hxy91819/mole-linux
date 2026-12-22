#!/usr/bin/env python3
"""Remove idle Git trees and idle tmp items. Rules: devcloud-patrol storage-rules「Git 树与 tmp 清理」.

In use (any one keeps the item): an unarchived BB thread bound to it, a process
cwd/open file/socket/mount inside it, any change within 3 days, or it holds a
BB project source. Idle Git trees: merged upstream -> delete; unmerged with
origin -> commit changes to devcloud-archive/<date>/<dir>, push, read back,
delete; no origin -> delete; changed credential-like file -> keep.
Idle non-Git tmp items -> delete. Preview by default; --execute acts.
"""
import argparse
import bisect
import contextlib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

IDLE = 3 * 86400
BB_WORKTREES = '/root/.bb/plugins/environment-git-worktree/host-data/worktrees'
# /root/.bb is skipped as BB's own data, but its worktree directory is scanned.
SCAN_ROOTS = ['/', '/data', BB_WORKTREES]
TMP_ROOTS = ['/data/system-tmp', '/var/tmp']
# Other tools' stores and data (sessions, memories, backups, services, other users): not ours to clean.
# Whole subtrees; `find -path` globs.
SKIP_PATHS = ['/proc', '/sys', '/dev', '/run', '/var/lib', '/data/docker',
              '/root/.cache', '/root/.npm', '/root/.cargo/registry', '/root/.cargo/git', '/root/go/pkg/mod',
              '/data/root-dev-cache/go-pkg-mod',
              '/root/.pyenv', '/root/.tmux', '/root/.codebuddy', '/root/.factory', '/root/.agentflow',
              '/root/.deepseek', '/root/.codexl', '/root/.codexm', '/root/.codexb', '/root/.codex-profiles',
              '/root/.gemini', '/root/.copilot',
              '/root/.bb', '/data/bb-data', '/data/codex',
              '/root/.local/state', '/data/.Trash-0', '/root/internal-agent-uninstall-backup-*', '/root/tkc-backups',
              '/data/opencraft-cd', '/data/home/*']
SKIP_NAMES = ['node_modules', '.pnpm-store', '.venv', 'site-packages']
# OS and session entries of tmp, as in systemd-tmpfiles defaults.
TMP_SYSTEM = re.compile(r'systemd-private-.*|\.(X11|ICE|font|XIM|Test)-unix|tmux-\d+|snap-private-tmp')
CREDENTIAL = re.compile(r'(^\.env(\..*)?$|\.pem$|\.key$|\.p12$|\.pfx$|^credentials.*\.json$|^id_(rsa|dsa|ecdsa|ed25519)$)')
STATE = Path('/root/.local/state/devcloud-storage-upkeep')
BB_PAGE = 500


class Abort(RuntimeError):
    """Evidence for the whole round is incomplete: delete nothing."""


class Keep(Exception):
    pass


# Repository-locating variables (`git rev-parse --local-env-vars`): inherited from a Git hook or
# a caller inside a repository they would point every command at that repository instead.
GIT_LOCAL_ENV = ('GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_CONFIG', 'GIT_CONFIG_PARAMETERS', 'GIT_CONFIG_COUNT',
                 'GIT_OBJECT_DIRECTORY', 'GIT_DIR', 'GIT_WORK_TREE', 'GIT_IMPLICIT_WORK_TREE', 'GIT_GRAFT_FILE',
                 'GIT_INDEX_FILE', 'GIT_NO_REPLACE_OBJECTS', 'GIT_REPLACE_REF_BASE', 'GIT_PREFIX',
                 'GIT_INTERNAL_SUPER_PREFIX', 'GIT_SHALLOW_FILE', 'GIT_COMMON_DIR')


def run(args, cwd=None, check=True, timeout=600, env=None, input=None):
    base = {k: v for k, v in os.environ.items() if k not in GIT_LOCAL_ENV}
    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout, input=input,
                            env=dict(base, GIT_TERMINAL_PROMPT='0', GIT_OPTIONAL_LOCKS='0', **(env or {})))
    if check and result.returncode:
        raise subprocess.CalledProcessError(result.returncode, args, result.stdout, result.stderr)
    return result


def git(path, *args, check=True, env=None, timeout=600, input=None):
    return run(['git', '-C', path, *args], check=check, env=env, timeout=timeout, input=input)


def inside(path, root):
    return path == root or path.startswith(root.rstrip('/') + '/')


def canonical(path):
    path = os.path.realpath(path)
    # /tmp is a bind mount of /data/system-tmp on this host.
    if inside(path, '/tmp') and os.path.isdir('/data/system-tmp') and os.path.samefile('/tmp', '/data/system-tmp'):
        path = '/data/system-tmp' + path[4:]
    return path


class Paths:
    """Sorted paths; contains(root) is true when a path is root or below it, or above it."""

    def __init__(self, paths, reasons=None):
        self.reasons = reasons or {}
        self.items = sorted(set(paths))

    def holder(self, root, above=False):
        i = bisect.bisect_left(self.items, root)
        if i < len(self.items) and self.items[i] == root:
            return self.reasons.get(root, root)
        i = bisect.bisect_left(self.items, root.rstrip('/') + '/')
        if i < len(self.items) and self.items[i].startswith(root.rstrip('/') + '/'):
            return self.reasons.get(self.items[i], self.items[i])
        if above:
            for parent in Path(root).parents:
                if str(parent) in self.reasons:
                    return self.reasons[str(parent)]
        return None


# --- in use: BB -----------------------------------------------------------

def bb_command():
    cli = os.environ.get('BB_CLI')
    if not cli:
        raise Abort('BB_CLI is not set; run devcloud_sweep_run.sh')
    path = Path(__file__).with_name('git_tree_sweep_bb_cli.py')
    spec = importlib.util.spec_from_file_location('bb_cli', path)
    module = importlib.util.module_from_spec(spec)
    exec(compile(path.read_bytes(), str(path), 'exec'), module.__dict__)
    return module.command_for(cli)


def bb_json(bb, *args):
    return json.loads(run([*bb, *args, '--json'], timeout=60).stdout)


def bb_pages(bb, kind, *filters):
    rows = {}
    while True:
        page = bb_json(bb, kind, 'list', *filters, '--limit', str(BB_PAGE), '--offset', str(len(rows)))
        if not isinstance(page, list):
            raise Abort(f'BB {kind} list is not a list')
        for row in page:
            if not isinstance(row, dict) or not row.get('id') or row['id'] in rows:
                raise Abort(f'BB {kind} list has an invalid or repeated record')
            rows[row['id']] = row
        if len(page) < BB_PAGE:
            return list(rows.values())


def bb_evidence():
    """Paths bound to unarchived threads, BB worktree thread IDs, project sources."""
    try:
        bb = bb_command()
        threads = [t for t in bb_pages(bb, 'thread', '--include-hidden') if t.get('archivedAt') is None]
        count = bb_json(bb, 'thread', 'count')['total']
        if sum(t.get('visibility') != 'hidden' for t in threads) < count:
            raise Abort(f'BB thread list incomplete: {len(threads)} listed, count says {count}')
        environments = {e['id']: e for e in bb_pages(bb, 'environment')}
        projects = bb_json(bb, 'project', 'list')
    except Abort:
        raise
    except Exception as exc:
        raise Abort(f'BB inventory unreadable: {exc}') from exc
    bound = {}
    for thread in threads:
        env_id = thread.get('environmentId')
        if not env_id:
            continue
        if env_id not in environments:
            raise Abort(f'BB environment {env_id} of unarchived thread {thread["id"]} is missing from the list')
        path = environments[env_id].get('path')
        if path:
            bound[canonical(path)] = 'unarchived BB thread ' + thread['id']
    sources = {canonical(s['path']): 'BB project source ' + p.get('id', '')
               for p in projects for s in p.get('sources') or [] if s.get('path')}
    return {'bound': Paths(bound, bound), 'threads': {t['id'] for t in threads}, 'sources': sources}


def bb_thread_of(path):
    """BB worktree instance directories are named <thread id>-<n>."""
    match = re.search(r'/worktrees/(thr_[a-z0-9_-]+)-\d+(/|$)', path)
    return match[1] if match else None


# --- in use: processes ----------------------------------------------------

def process_paths():
    """cwd, exe, open files and mapped files of every process, bound unix sockets, mounts."""
    found = {}
    try:
        pids = [p for p in os.listdir('/proc') if p.isdigit() and int(p) != os.getpid()]
    except OSError as exc:
        raise Abort(f'/proc unreadable: {exc}') from exc

    def add(value, pid):
        if value.startswith('/'):
            found.setdefault(canonical(value.removesuffix(' (deleted)')), f'process {pid}')
    for pid in pids:
        base = f'/proc/{pid}'
        try:
            for name in ('cwd', 'exe'):
                with contextlib.suppress(FileNotFoundError):
                    add(os.readlink(f'{base}/{name}'), pid)
            for fd in os.listdir(f'{base}/fd'):
                with contextlib.suppress(FileNotFoundError):
                    add(os.readlink(f'{base}/fd/{fd}'), pid)
            for line in Path(f'{base}/maps').read_text().splitlines():
                parts = line.split(None, 5)
                if len(parts) == 6:
                    add(parts[5], pid)
        except (FileNotFoundError, ProcessLookupError):
            continue  # the process exited during the scan
        except OSError as exc:
            raise Abort(f'/proc scan failed at {base}: {exc}') from exc
    try:
        sockets = Path('/proc/net/unix').read_text().splitlines()[1:]
        mounts = Path('/proc/self/mountinfo').read_text().splitlines()
    except OSError as exc:
        raise Abort(f'/proc scan failed: {exc}') from exc
    for line in sockets:
        parts = line.split()
        if len(parts) == 8:
            add(parts[7], 'socket')
    for line in mounts:
        point = re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), line.split()[4])
        if point != '/':
            found.setdefault(canonical(point), 'mount point')
    return Paths(found, found)


# --- in use: recent change ------------------------------------------------

def walk(path, extra=(), skip=(), quiet=None):
    """Latest mtime and allocated bytes. Paths in `quiet` count as bytes, not as activity; by default
    that is Git object storage (fetching objects for the merge check must not make a tree look used)."""
    info = os.lstat(path)
    if not os.path.isdir(path) or os.path.islink(path):
        return info.st_mtime, info.st_blocks * 512
    latest, size, seen = info.st_mtime, info.st_blocks * 512, set()
    quiet_paths = {os.path.join(path, '.git', 'objects')} if quiet is None else set(quiet)
    stack = [(path, False), *((e, e in quiet_paths) for e in extra)]
    while stack:
        current, muted = stack.pop()
        try:
            entries = list(os.scandir(current))
        except (FileNotFoundError, NotADirectoryError):
            continue
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if (info.st_dev, info.st_ino) not in seen:
                seen.add((info.st_dev, info.st_ino))
                size += info.st_blocks * 512
            hidden = muted or entry.path in quiet_paths
            if not hidden:
                latest = max(latest, info.st_mtime)
            if entry.is_dir(follow_symlinks=False) and entry.path not in skip:
                stack.append((entry.path, hidden))
    return latest, size


def activity(path, kind, trees=(), files_only=False):
    """walk() plus a linked tree's own gitdir (index, HEAD, reflog); nested trees are their own items.
    files_only ignores Git metadata, for the recheck after this round's own commit and push wrote it."""
    extra = []
    if kind == 'linked':
        probe = git(path, 'rev-parse', '--absolute-git-dir', check=False)
        extra = [probe.stdout.strip()] if probe.returncode == 0 else []
    quiet = [os.path.join(path, '.git'), *extra] if files_only else None
    return walk(path, extra, {t for t in trees if t != path and inside(t, path)}, quiet)


# --- discovery ------------------------------------------------------------

def discover():
    """Every .git marker on the local disks outside other tools' stores."""
    prune = []
    for skip in SKIP_PATHS:
        prune += ['-path', skip, '-o']
    for name in SKIP_NAMES:
        prune += ['-name', name, '-o']
    roots = [r for r in SCAN_ROOTS if os.path.isdir(r)]
    result = subprocess.run(['find', *roots, '-xdev', '(', *prune[:-1], ')', '-prune', '-o',
                             '-name', '.git', '-print0', '-prune'], capture_output=True)
    errors = [line for line in result.stderr.decode(errors='replace').splitlines()
              if 'No such file or directory' not in line]
    if result.returncode and errors:
        raise Abort('discovery failed: ' + '; '.join(errors[:3]))
    trees = {}
    for marker in result.stdout.decode(errors='surrogateescape').split('\0'):
        if not marker:
            continue
        tree = os.path.dirname(marker)
        if os.path.islink(marker) or os.path.islink(tree):
            continue
        kind = 'clone' if os.path.isdir(marker) else 'linked'
        if kind == 'linked':
            try:
                gitdir = Path(marker).read_text().strip().removeprefix('gitdir: ')
            except OSError:
                gitdir = ''
            gitdir = os.path.normpath(os.path.join(tree, gitdir)) if gitdir else ''
            if '/modules/' in gitdir:
                continue  # a submodule checkout belongs to its parent tree
            if '/worktrees/' not in gitdir:
                kind = 'clone'
        trees[canonical(tree)] = kind
    return trees


def tmp_items(trees):
    trees = Paths(trees)
    items = []
    for root in TMP_ROOTS:
        with contextlib.suppress(FileNotFoundError):
            for entry in os.scandir(root):
                if TMP_SYSTEM.fullmatch(entry.name):
                    continue
                path = canonical(entry.path) if not entry.is_symlink() else entry.path
                if trees.holder(path):
                    continue  # Git trees inside follow the Git rules
                items.append(path)
    return items


# --- Git decisions --------------------------------------------------------

def git_state(path):
    """None when Git cannot use this tree (broken .git or lost gitdir)."""
    probe = git(path, 'rev-parse', '--absolute-git-dir', check=False)
    if probe.returncode:
        return None
    gitdir = probe.stdout.strip()
    common = git(path, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip()
    head = git(path, 'rev-parse', '-q', '--verify', 'HEAD^{commit}', check=False).stdout.strip() or None
    changes = git(path, 'status', '--porcelain=v1', '-z', '--untracked-files=all').stdout
    paths = [entry[3:] for entry in changes.split('\0') if len(entry) > 3]
    # Ignored files are not changes, but a .env is usually ignored; ignored directories stay collapsed.
    ignored = git(path, 'ls-files', '-z', '--others', '--ignored', '--exclude-standard', '--directory').stdout
    stashes = git(path, 'stash', 'list', '--format=%H').stdout.split()
    origin = git(path, 'remote', 'get-url', 'origin', check=False)
    # A clone's local branches are its own; a linked tree's other branches live on in its main repository.
    branches = [] if gitdir != common else git(path, 'for-each-ref', '--format=%(objectname)', 'refs/heads').stdout.split()
    # Other worktrees registered on a clone and still present (prunable ones are gone already).
    listing = git(path, 'worktree', 'list', '--porcelain').stdout.split('\n\n') if gitdir == common else []
    linked = sum(1 for entry in listing[1:] if entry.strip() and '\nprunable' not in entry)
    return {'gitdir': gitdir, 'common': common, 'head': head, 'changed': paths, 'stashes': stashes,
            'ignored': [entry.rstrip('/') for entry in ignored.split('\0') if entry], 'linked': linked,
            'origin': origin.stdout.strip() if origin.returncode == 0 else None, 'branches': branches}


def origin_heads(path):
    out = git(path, 'ls-remote', '--symref', 'origin', 'HEAD', 'refs/heads/*', timeout=120).stdout
    heads, default = {}, None
    for line in out.splitlines():
        if line.startswith('ref: '):
            default = line.split()[1]
        else:
            sha, ref = line.split('\t')
            heads[ref] = sha
    # Objects only: no ref, FETCH_HEAD or reflog changes in the tree.
    refs = sorted(ref for ref in heads if ref.startswith('refs/heads/'))
    if refs:
        git(path, 'fetch', '-q', '--no-tags', '--no-write-fetch-head', '--refmap=', 'origin', *refs,
            check=False, timeout=600)
    return heads, heads.get(default)


def merged(path, state):
    """Clean, and every local commit is upstream (reachable, cherry-equivalent or tracked)."""
    if state['changed'] or state['stashes']:
        return False, 'uncommitted changes'
    tips = set(state['branches']) | ({state['head']} if state['head'] else set())
    local = git(path, 'rev-list', *tips, '--not', '--remotes=origin').stdout.split() if tips else []
    if not local:
        return True, 'no local-only commits'
    try:
        heads, default = origin_heads(path)
    except subprocess.SubprocessError:
        return False, 'origin unreachable'
    probe = git(path, 'cat-file', '--batch-check', input=''.join(sha + '\n' for sha in set(heads.values())))
    present = [line.split()[0] for line in probe.stdout.splitlines() if line.split()[1:2] == ['commit']]
    excluded = ''.join('^' + sha + '\n' for sha in present)
    pending = [tip for tip in tips if git(path, 'rev-list', '--max-count=1', '--stdin',
                                          input=tip + '\n' + excluded).stdout.strip()]
    if not pending:
        return True, 'reachable from origin branches'
    if default in present and all(
            not any(line.startswith('+') for line in git(path, 'cherry', default, tip).stdout.splitlines())
            for tip in pending):
        return True, 'patch-equivalent to origin default branch'
    return False, 'local commits not on origin'


def archive_commit(path, state):
    """A commit holding the working tree (tracked + untracked, not ignored), HEAD, branches and stashes."""
    env = dict(GIT_AUTHOR_NAME='devcloud-sweep', GIT_AUTHOR_EMAIL='devcloud-sweep@localhost',
               GIT_COMMITTER_NAME='devcloud-sweep', GIT_COMMITTER_EMAIL='devcloud-sweep@localhost',
               GIT_AUTHOR_DATE='@0 +0000', GIT_COMMITTER_DATE='@0 +0000')  # same content, same SHA
    extra = sorted(set(state['branches']) - {state['head']}) + state['stashes']
    if not state['changed'] and not extra:
        return state['head']
    with tempfile.TemporaryDirectory(prefix='devcloud-sweep-') as scratch:
        index = os.path.join(scratch, 'index')
        if os.path.exists(os.path.join(state['gitdir'], 'index')):
            shutil.copyfile(os.path.join(state['gitdir'], 'index'), index)
        env['GIT_INDEX_FILE'] = index
        git(path, 'add', '-A', env=env)
        tree = git(path, 'write-tree', env=env).stdout.strip()
    parents = [arg for sha in [state['head'], *extra] if sha for arg in ('-p', sha)]
    return git(path, 'commit-tree', tree, *parents, '-m', 'devcloud-sweep archive of ' + path, env=env).stdout.strip()


def push_archive(path, state, sha, day):
    """Push sha to origin as devcloud-archive/<day>/<dir>; return the branch once read back."""
    name = f'refs/heads/devcloud-archive/{day}/' + (re.sub(r'[^A-Za-z0-9._-]+', '-', os.path.basename(path)) or 'tree')
    remote = dict(reversed(line.split('\t')) for line in git(
        path, 'ls-remote', 'origin', 'refs/heads/devcloud-archive/*', timeout=120).stdout.splitlines())
    same = [ref for ref, value in remote.items() if value == sha]
    if same:
        return same[0]  # an earlier round already pushed exactly this content
    if name in remote:
        name += '-' + hashlib.sha256(path.encode()).hexdigest()[:8]
        if name in remote:
            raise Keep('archive branch name already used')
    git(path, 'push', '--no-verify', '-q', 'origin', f'{sha}:{name}', timeout=900)
    out = git(path, 'ls-remote', 'origin', name, timeout=120).stdout.split()
    if not out or out[0] != sha:
        raise Keep('pushed archive branch does not read back the same SHA')
    return name


# --- plan and act ---------------------------------------------------------

def in_use(path, evidence, processes, latest, now):
    reason = evidence['bound'].holder(path, above=True)
    if reason:
        return reason
    thread = bb_thread_of(path)
    if thread and thread in evidence['threads']:
        return 'unarchived BB thread ' + thread
    for source, reason in evidence['sources'].items():
        if inside(source, path):
            return reason
    reason = processes.holder(path)
    if reason:
        return reason
    if now - latest < IDLE:
        return 'modified within 3 days'
    return None


def decide_git(item, state):
    """('delete'|'push'|'keep', reason) for an idle tree."""
    if state is None:
        return 'delete', 'no origin (Git cannot read this tree)'
    secrets = sorted(p for p in state['changed'] + state['ignored'] if CREDENTIAL.search(os.path.basename(p)))
    if secrets:
        return 'keep', 'credential-like file changed: ' + secrets[0]
    if state['linked']:
        return 'keep', 'has linked worktrees'
    if not state['origin']:
        return 'delete', 'no origin'
    ok, why = merged(item['path'], state)
    return ('delete', 'merged: ' + why) if ok else ('push', why)


def plan(trees, items, evidence, processes, now):
    rows = []
    for done, (path, kind) in enumerate(sorted(trees.items(), key=lambda pair: (pair[1] != 'linked', -pair[0].count('/')))):
        if done and done % 200 == 0:
            print(f'devcloud-sweep: planned {done}/{len(trees)} Git trees', file=sys.stderr, flush=True)
        row = {'path': path, 'kind': kind}
        try:
            latest, row['bytes'] = activity(path, kind, trees)  # before any Git command runs here
            reason = in_use(path, evidence, processes, latest, now)
            if not reason and any(other != path and inside(other, path) for other in trees):
                reason = 'contains another Git tree'
            if reason:
                row.update(action='keep', reason='in use: ' + reason)
            else:
                state = git_state(path)
                row['action'], row['reason'] = decide_git(row, state)
                if state and state['origin']:
                    row['origin'] = redact(state['origin'])
        except (OSError, subprocess.SubprocessError) as exc:
            row.update(action='keep', reason=redact(f'unreadable: {exc}'))
        rows.append(row)
    for path in items:
        row = {'path': path, 'kind': 'tmp'}
        try:
            latest, row['bytes'] = walk(path)
            reason = processes.holder(path) or ('modified within 3 days' if now - latest < IDLE else None)
            row.update(action='keep', reason='in use: ' + reason) if reason else row.update(action='delete', reason='idle')
        except FileNotFoundError:
            row.update(action='keep', reason='vanished')
        rows.append(row)
    return rows


def remove(row, trees, now, processes):
    """Recheck processes and recent change, then delete through the owner where there is one."""
    path = row['path']
    latest, _ = activity(path, row['kind'], trees, files_only=True) if row['kind'] != 'tmp' else walk(path)
    reason = processes.holder(path) or ('modified within 3 days' if now - latest < IDLE else None)
    if reason:
        raise Keep('in use: ' + reason)
    state = git_state(path) if row['kind'] != 'tmp' else None
    if row['kind'] == 'linked' and state:
        # Git decides; a dirty or locked worktree is refused and stays.
        # Git matches the path it registered, which may be spelled through /tmp.
        registered = os.path.join(state['gitdir'], 'gitdir')
        target = os.path.dirname(open(registered).read().strip()) if os.path.isfile(registered) else path
        result = git(state['common'], 'worktree', 'remove', target, check=False)
        if result.returncode:
            raise Keep('git refused: ' + (' '.join(result.stderr.split()) or 'unknown'))
        return
    if state:
        git(path, 'worktree', 'prune', check=False)
        if git(path, 'worktree', 'list', '--porcelain').stdout.count('worktree ') > 1:
            raise Keep('has linked worktrees')
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def execute(rows, trees, day, log):
    processes, taken = process_paths(), time.monotonic()
    for row in rows:
        if row['action'] == 'keep':
            continue
        if time.monotonic() - taken > 60:
            processes, taken = process_paths(), time.monotonic()
        try:
            if row['action'] == 'push':
                state = git_state(row['path'])
                again = decide_git(row, state)
                if again[0] != 'push':
                    raise Keep('state changed after plan: ' + again[1])
                row['sha'] = archive_commit(row['path'], state)
                try:
                    row['branch'] = push_archive(row['path'], state, row['sha'], day)
                except subprocess.SubprocessError as exc:
                    raise Keep('push failed; retry next round: '
                               + redact(' '.join((getattr(exc, 'stderr', '') or str(exc)).split()))[:300])
                row['remote'] = redact(state['origin'])
            remove(row, trees, time.time(), processes)
            row['result'] = 'removed'
        except Keep as exc:
            row.update(result='kept', reason=str(exc))
        except (OSError, subprocess.SubprocessError) as exc:
            row.update(result='kept', reason=redact(f'failed: {exc}'))
        with log.open('a') as stream:
            stream.write(json.dumps(row) + '\n')


def category(row):
    """Report bucket: outcome, action and the rule that decided it (without per-item details)."""
    reason = re.sub(r'^(in use: (?:unarchived BB thread|BB project source|process)) .*', r'\1', row['reason'])
    reason = reason if reason.startswith('in use: ') else reason.split(':')[0]
    return ' '.join(filter(None, [row.get('result'), row['action'], row['kind'] == 'tmp' and 'tmp'])) + ': ' + reason


def redact(text):
    """Drop user:token@ from any URL in text before it reaches a report."""
    return re.sub(r'(://)[^@/\s]*@', r'\1', text)


def destination(url):
    """host/owner/repo of a remote URL, without scheme, credentials or .git."""
    url = url.strip()
    match = re.match(r'^[a-z][a-z0-9+.-]*://(?:[^@/]*@)?([^/:]+)(?::\d+)?/(.*)$', url) \
        or re.match(r'^(?:[^@/]+@)?([^/:]+):(?!/)(.*)$', url)
    if not match:
        return 'local:' + url
    return match[1].lower() + '/' + re.sub(r'\.git$', '', match[2].strip('/'))


def destinations(rows):
    out = {}
    for row in rows:
        if row['action'] == 'push' and row.get('origin'):
            bucket = out.setdefault(destination(row['origin']), {'items': 0, 'bytes': 0})
            bucket['items'] += 1
            bucket['bytes'] += row.get('bytes') or 0
    return dict(sorted(out.items(), key=lambda pair: -pair[1]['bytes']))


def summarize(rows):
    out = {}
    for row in rows:
        key = category(row)
        bucket = out.setdefault(key, {'items': 0, 'bytes': 0})
        bucket['items'] += 1
        bucket['bytes'] += row.get('bytes') or 0
    return out


def available():
    return {disk: os.statvfs(disk).f_bavail * os.statvfs(disk).f_frsize for disk in ('/', '/data') if os.path.isdir(disk)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--state-dir', default=str(STATE))
    args = parser.parse_args(argv)
    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    state_dir = Path(args.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    report = {'mode': 'execute' if args.execute else 'preview', 'started': stamp, 'available_before': available()}
    try:
        clock = time.monotonic()
        timings = report['seconds'] = {}

        def lap(name):
            nonlocal clock
            timings[name] = round(time.monotonic() - clock, 1)
            clock = time.monotonic()
            print(f'devcloud-sweep: {name} done in {timings[name]}s', file=sys.stderr, flush=True)
        evidence = bb_evidence()
        processes = process_paths()
        lap('evidence')
        trees = discover()
        lap('discover')
        rows = plan(trees, tmp_items(trees), evidence, processes, time.time())
        lap('plan')
        if args.execute:
            execute(rows, trees, stamp[:8], state_dir / f'devcloud-sweep-{stamp}.jsonl')
            lap('execute')
        report.update(complete=True, items=rows)
    except Abort as exc:
        report.update(complete=False, error=str(exc), items=[])
    report['available_after'] = available()
    report['summary'] = summarize(report['items'])
    report['push_destinations'] = destinations(report['items'])
    report['pushed'] = [{k: row.get(k) for k in ('path', 'remote', 'branch', 'sha', 'result')}
                        for row in report['items'] if row.get('branch')]
    (state_dir / f'devcloud-sweep-{stamp}.json').write_text(json.dumps(report, indent=1))
    print(json.dumps({k: report[k] for k in report if k != 'items'}, indent=1))
    return 0 if report['complete'] else 3


if __name__ == '__main__':
    sys.exit(main())
