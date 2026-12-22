#!/usr/bin/env python3
"""Clean up idle Git trees (linked worktrees and clones). Rules: devcloud-patrol storage-rules「Git 树清理」.

Every Git tree found in the scan roots is judged on its own:
  in use within 14 days (file change, a process inside, or BB activity)  -> keep
  main workspace (BB project source, /data/code/<name>, has linked trees) -> keep
  no main workspace to receive secrets or a local branch                  -> keep, report for the owner
  credential files not in Git history -> copy to <main>/.local/devcloud-secrets/<day>/<dir>/
  merged upstream -> delete
  otherwise commit everything to devcloud-archive/<day>/<dir> and push it to origin;
  no origin or the push fails -> the same branch goes to the main workspace instead; then delete.
Non-Git items in tmp are never deleted; the report lists their size. Preview by default; --execute acts.
BB is only one source of evidence: a missing or partial BB inventory never stops the round.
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

IDLE = 14 * 86400
DAY_MS = 86400 * 1000
BB_WORKTREES = '/root/.bb/plugins/environment-git-worktree/host-data/worktrees'
# /root/.bb is skipped as BB's own data, but its worktree directory is scanned.
SCAN_ROOTS = ['/', '/data', BB_WORKTREES]
CODE_ROOT = '/data/code'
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
TEMPLATE = ('.example', '.sample', '.template', '.dist')
SECRETS_DIR = '.local/devcloud-secrets'
STATE = Path('/root/.local/state/devcloud-storage-upkeep')
BB_PAGE = 500
TOP = 20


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
    """Sorted paths; holder(root) names the entry at or below root (or above it, if asked)."""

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


# --- in use: BB (auxiliary) -----------------------------------------------

def bb_command():
    cli = os.environ.get('BB_CLI')
    if not cli:
        raise RuntimeError('BB_CLI is not set')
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
            raise RuntimeError(f'BB {kind} list is not a list')
        new = 0
        for row in page:
            if isinstance(row, dict) and row.get('id') and row['id'] not in rows:
                rows[row['id']] = row
                new += 1
        if len(page) < BB_PAGE or not new:
            return list(rows.values())


def thread_activity(thread):
    """Latest activity of a thread in ms, or None when it is running or queued (always in use)."""
    if thread.get('status') == 'active' or thread.get('queuedWork'):
        return None
    return max((thread.get(key) or 0) for key in
               ('updatedAt', 'latestAttentionAt', 'lastReadAt', 'statusChangedAt', 'createdAt'))


def bb_evidence(now):
    """Paths of BB threads active within 14 days, BB worktree thread IDs, project sources.
    Only adds reasons to keep; when BB is missing or unreadable the round goes on without it."""
    found = {'bound': Paths([]), 'threads': {}, 'sources': {}, 'status': 'complete'}
    try:
        bb = bb_command()
        threads = [t for t in bb_pages(bb, 'thread', '--include-hidden') if t.get('archivedAt') is None]
        environments = {e['id']: e for e in bb_pages(bb, 'environment')}
        projects = bb_json(bb, 'project', 'list')
        with contextlib.suppress(Exception):
            count = bb_json(bb, 'thread', 'count')['total']
            if sum(t.get('visibility') != 'hidden' for t in threads) < count:
                found['status'] = f'partial: {len(threads)} threads listed, count says {count}'
    except Exception as exc:
        found['status'] = f'unavailable: {exc}'[:300]
        return found
    active, bound = {}, {}
    for thread in threads:
        last = thread_activity(thread)
        if last is not None and now * 1000 - last >= IDLE * 1000:
            continue
        when = 'running' if last is None else 'last activity ' + time.strftime('%Y-%m-%d', time.localtime(last / 1000))
        active[thread['id']] = f'BB thread {thread["id"]} ({when})'
        env = environments.get(thread.get('environmentId') or '')
        if env and env.get('path'):
            bound[canonical(env['path'])] = active[thread['id']]
    sources = {canonical(s['path']): 'BB project source ' + p.get('id', '')
               for p in projects if isinstance(p, dict) for s in p.get('sources') or [] if s.get('path')}
    found.update(bound=Paths(bound, bound), threads=active, sources=sources)
    return found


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
    """Top-level non-Git entries of tmp. They are only measured for the report, never deleted."""
    trees = Paths(trees)
    items = []
    for root in TMP_ROOTS:
        with contextlib.suppress(FileNotFoundError):
            for entry in os.scandir(root):
                if TMP_SYSTEM.fullmatch(entry.name):
                    continue
                path = canonical(entry.path) if not entry.is_symlink() else entry.path
                if trees.holder(path):
                    continue  # holds Git trees, which follow the Git rules
                items.append(path)
    return items


# --- Git state ------------------------------------------------------------

def porcelain(text):
    """(code, path) from `git status --porcelain=v1 -z`; a rename's source entry is skipped."""
    out, entries, i = [], text.split('\0'), 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        out.append((entry[:2], entry[3:]))
        if entry[0] in 'RC':
            i += 1
    return out


def secret_files(path, changes, ignored):
    """Credential-like files whose content is not in Git history: new, modified or ignored ones.
    Deleted files and templates (*.example and the like) are not secrets to keep."""
    def wanted(rel):
        name = os.path.basename(rel)
        return CREDENTIAL.search(name) and not name.lower().endswith(TEMPLATE) and \
            os.path.isfile(os.path.join(path, rel)) and not os.path.islink(os.path.join(path, rel))
    found = {rel for code, rel in changes if 'D' not in code and wanted(rel)}
    for rel in ignored:
        full = os.path.join(path, rel)
        if os.path.isdir(full) and not os.path.islink(full):
            for parent, dirs, files in os.walk(full):
                dirs[:] = [d for d in dirs if d not in SKIP_NAMES and d != '.git']
                found.update(os.path.relpath(os.path.join(parent, f), path) for f in files
                             if wanted(os.path.relpath(os.path.join(parent, f), path)))
        elif wanted(rel):
            found.add(rel)
    return sorted(found)


def git_state(path):
    """None when Git cannot use this tree (broken .git or lost gitdir)."""
    probe = git(path, 'rev-parse', '--absolute-git-dir', check=False)
    if probe.returncode:
        return None
    gitdir = probe.stdout.strip()
    common = git(path, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip()
    head = git(path, 'rev-parse', '-q', '--verify', 'HEAD^{commit}', check=False).stdout.strip() or None
    changes = porcelain(git(path, 'status', '--porcelain=v1', '-z', '--untracked-files=all').stdout)
    # Ignored files are not changes, but a .env is usually ignored; ignored directories stay collapsed.
    ignored = [e.rstrip('/') for e in git(path, 'ls-files', '-z', '--others', '--ignored', '--exclude-standard',
                                          '--directory').stdout.split('\0') if e]
    stashes = git(path, 'stash', 'list', '--format=%H').stdout.split()
    origin = git(path, 'remote', 'get-url', 'origin', check=False)
    # A clone's local branches are its own; a linked tree's other branches live on in its main repository.
    branches = [] if gitdir != common else git(path, 'for-each-ref', '--format=%(objectname)', 'refs/heads').stdout.split()
    listing = git(path, 'worktree', 'list', '--porcelain').stdout.split('\n\n')
    # Other worktrees registered on a clone and still present (prunable ones are gone already).
    linked = sum(1 for entry in listing[1:] if entry.strip() and '\nprunable' not in entry) if gitdir == common else 0
    main = listing[0].split('\n', 1)[0].removeprefix('worktree ') if listing and listing[0].startswith('worktree ') else None
    secrets = secret_files(path, changes, ignored)
    return {'gitdir': gitdir, 'common': common, 'head': head, 'stashes': stashes, 'linked': linked,
            'changed': [rel for _, rel in changes if rel not in secrets], 'secrets': secrets,
            'main': canonical(main) if main else None, 'branches': branches,
            'origin': origin.stdout.strip() if origin.returncode == 0 else None}


def root_commits(path):
    out = git(path, 'rev-list', '--max-parents=0', '--all', check=False, timeout=120)
    return set(out.stdout.split()) if out.returncode == 0 else set()


def normal_url(url):
    return destination(url).lower() if url else None


# --- main workspaces --------------------------------------------------------

def main_workspaces(trees, evidence):
    """Clones that receive secrets and local branches, and are never cleaned themselves: BB project
    sources, top-level repositories of /data/code, and repositories that still have linked worktrees."""
    found = {}
    for path, kind in trees.items():
        if kind != 'clone':
            continue
        reason = None
        for source, why in evidence['sources'].items():
            if path == source or inside(source, path):
                reason = why
        if reason is None and os.path.dirname(path) == CODE_ROOT:
            reason = 'top-level repository of ' + CODE_ROOT
        if reason is None:
            listing = git(path, 'worktree', 'list', '--porcelain', check=False).stdout.split('\n\n')
            if sum(1 for e in listing[1:] if e.strip() and '\nprunable' not in e):
                reason = 'has linked worktrees'
        if reason:
            found[path] = reason
    return found


class Destinations:
    """Find the main workspace of an idle clone: same origin URL first, then a shared root commit."""

    def __init__(self, mains):
        self.mains = mains
        self.origins = {}
        self.roots = None
        for path in mains:
            url = git(path, 'remote', 'get-url', 'origin', check=False)
            if url.returncode == 0:
                self.origins.setdefault(normal_url(url.stdout.strip()), []).append(path)

    @staticmethod
    def rank(paths):
        return sorted(paths, key=lambda p: (os.path.dirname(p) != CODE_ROOT, p.count('/'), p))

    def find(self, path, state):
        if path in self.mains:
            return None
        candidates = []
        if state['origin']:
            local = state['origin'].removeprefix('file://')
            if local.startswith('/') and os.path.isdir(local) and canonical(local) in self.mains:
                candidates = [canonical(local)]  # cloned from a main workspace on this host
            else:
                candidates = self.origins.get(normal_url(state['origin']), [])
        if not candidates:
            if self.roots is None:
                self.roots = {main: root_commits(main) for main in self.mains}
            mine = root_commits(path)
            candidates = [main for main, roots in self.roots.items() if mine & roots]
        candidates = [c for c in candidates if not inside(c, path) and not inside(path, c)]
        return self.rank(candidates)[0] if candidates else None


# --- Git decisions --------------------------------------------------------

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
    """Clean (secrets aside), and every local commit is upstream (reachable, cherry-equivalent or tracked)."""
    if state['changed'] or state['stashes']:
        return False, 'uncommitted changes'
    tips = set(state['branches']) | ({state['head']} if state['head'] else set())
    if not tips:
        return True, 'no commits and no changes'
    if not state['origin']:
        return False, 'no origin'
    local = git(path, 'rev-list', *tips, '--not', '--remotes=origin').stdout.split()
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


def decide(row, state, destinations):
    """('delete'|'archive'|'report'|'keep', reason) for an idle tree; sets row['main']."""
    if state is None:
        return 'report', 'Git cannot read this tree (broken .git or main repository gone)'
    if row['kind'] == 'linked':
        main = state['main'] or state['common']
    else:
        if state['linked']:
            return 'keep', 'main workspace: has linked worktrees'
        main = destinations.find(row['path'], state)
        if main is None:
            return 'report', 'no main workspace found (same origin or shared root commit)'
    row['main'] = main
    if state['secrets']:
        row['secrets'] = len(state['secrets'])
    ok, why = merged(row['path'], state)
    return ('delete', 'merged: ' + why) if ok else ('archive', why)


def plan(trees, evidence, processes, now):
    mains = main_workspaces(trees, evidence)
    destinations = Destinations(mains)
    rows = []
    for done, (path, kind) in enumerate(sorted(trees.items(), key=lambda pair: (pair[1] != 'linked', -pair[0].count('/')))):
        if done and done % 200 == 0:
            print(f'devcloud-sweep: planned {done}/{len(trees)} Git trees', file=sys.stderr, flush=True)
        row = {'path': path, 'kind': kind}
        try:
            latest, row['bytes'] = activity(path, kind, trees)  # before any Git command runs here
            reason = in_use(path, evidence, processes, latest, now)
            if reason:
                row.update(action='keep', reason='in use: ' + reason)
            elif path in mains:
                row.update(action='keep', reason='main workspace: ' + mains[path])
            elif any(other != path and inside(other, path) for other in trees):
                row.update(action='keep', reason='contains another Git tree')
            else:
                state = git_state(path)
                row['action'], row['reason'] = decide(row, state, destinations)
                if state and state['origin']:
                    row['origin'] = redact(state['origin'])
        except (OSError, subprocess.SubprocessError) as exc:
            row.update(action='keep', reason=redact(f'unreadable: {exc}'))
        rows.append(row)
    return rows


def in_use(path, evidence, processes, latest, now):
    # The thread's own environment (or a tree holding it); trees nested inside a project checkout
    # environment are their own items with their own evidence.
    reason = evidence['bound'].holder(path)
    if reason:
        return reason
    thread = bb_thread_of(path)
    if thread and thread in evidence['threads']:
        return evidence['threads'][thread]
    reason = processes.holder(path)
    if reason:
        return reason
    if now - latest < IDLE:
        return 'modified within 14 days'
    return None


def tmp_report(items):
    """Size of non-Git tmp entries; listed for the owner, never deleted."""
    rows = []
    for path in items:
        with contextlib.suppress(OSError):
            latest, size = walk(path)
            rows.append({'path': path, 'bytes': size, 'modified': time.strftime('%Y-%m-%d', time.localtime(latest))})
    rows.sort(key=lambda r: -r['bytes'])
    return {'items': len(rows), 'bytes': sum(r['bytes'] for r in rows), 'top': rows[:TOP]}


# --- act --------------------------------------------------------------------

def save_secrets(row, state, day):
    """Copy credential files to <main>/.local/devcloud-secrets/<day>/<dir>/ (0600), verify, return the dir."""
    main = row['main']
    target = os.path.join(main, SECRETS_DIR, day, re.sub(r'[^A-Za-z0-9._-]+', '-', os.path.basename(row['path'])) or 'tree')
    if os.path.exists(target):
        target += '-' + hashlib.sha256(row['path'].encode()).hexdigest()[:8]
    if os.path.isdir(os.path.join(main, '.git')) or os.path.isfile(os.path.join(main, '.git')):
        ignored = git(main, 'check-ignore', '-q', os.path.join(SECRETS_DIR, 'probe'), check=False).returncode == 0
        if not ignored:
            exclude = os.path.join(git(main, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip(),
                                   'info', 'exclude')
            os.makedirs(os.path.dirname(exclude), exist_ok=True)
            with open(exclude, 'a') as stream:
                stream.write('\n/.local/\n')
    for rel in state['secrets']:
        source, dest = os.path.join(row['path'], rel), os.path.join(target, rel)
        os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
        data = Path(source).read_bytes()
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
        if Path(dest).read_bytes() != data:
            raise Keep('secret copy does not read back: ' + rel)
    return target


def archive_commit(path, state):
    """A commit holding the working tree (tracked + untracked, not ignored, no secrets), HEAD, branches, stashes."""
    env = dict(GIT_AUTHOR_NAME='devcloud-sweep', GIT_AUTHOR_EMAIL='devcloud-sweep@localhost',
               GIT_COMMITTER_NAME='devcloud-sweep', GIT_COMMITTER_EMAIL='devcloud-sweep@localhost',
               GIT_AUTHOR_DATE='@0 +0000', GIT_COMMITTER_DATE='@0 +0000', GIT_LITERAL_PATHSPECS='1')
    extra = sorted(set(state['branches']) - {state['head']}) + state['stashes']
    if not state['changed'] and not extra and state['head']:
        return state['head']
    with tempfile.TemporaryDirectory(prefix='devcloud-sweep-') as scratch:
        index = os.path.join(scratch, 'index')
        if os.path.exists(os.path.join(state['gitdir'], 'index')):
            shutil.copyfile(os.path.join(state['gitdir'], 'index'), index)
        env['GIT_INDEX_FILE'] = index
        git(path, 'add', '-A', env=env)
        if state['secrets']:
            # Secrets stay out of the branch: tracked ones keep their committed version, new ones are left out.
            listed = '\0'.join(state['secrets']) + '\0'
            git(path, 'rm', '--cached', '-q', '--ignore-unmatch', '--pathspec-from-file=-', '--pathspec-file-nul',
                env=env, input=listed)
            tracked = [rel for rel in state['secrets'] if state['head'] and
                       git(path, 'cat-file', '-e', f'{state["head"]}:{rel}', check=False).returncode == 0]
            if tracked:
                git(path, 'reset', '-q', state['head'], '--pathspec-from-file=-', '--pathspec-file-nul',
                    env=env, input='\0'.join(tracked) + '\0')
        tree = git(path, 'write-tree', env=env).stdout.strip()
    parents = [arg for sha in [state['head'], *extra] if sha for arg in ('-p', sha)]
    return git(path, 'commit-tree', tree, *parents, '-m', 'devcloud-sweep archive of ' + path, env=env).stdout.strip()


def branch_name(path, day, existing, sha):
    """devcloud-archive/<day>/<dir>; reuse a branch already holding sha, else avoid taken names."""
    same = [ref for ref, value in existing.items() if value == sha]
    if same:
        return same[0], True
    name = f'refs/heads/devcloud-archive/{day}/' + (re.sub(r'[^A-Za-z0-9._-]+', '-', os.path.basename(path)) or 'tree')
    if name in existing:
        name += '-' + hashlib.sha256(path.encode()).hexdigest()[:8]
        if name in existing:
            raise Keep('archive branch name already used')
    return name, False


def push_archive(path, sha, day):
    """Push sha to origin as devcloud-archive/<day>/<dir>; return the branch once read back."""
    existing = dict(reversed(line.split('\t')) for line in git(
        path, 'ls-remote', 'origin', 'refs/heads/devcloud-archive/*', timeout=120).stdout.splitlines())
    name, done = branch_name(path, day, existing, sha)
    if not done:
        git(path, 'push', '--no-verify', '-q', 'origin', f'{sha}:{name}', timeout=900)
    out = git(path, 'ls-remote', 'origin', name, timeout=120).stdout.split()
    if not out or out[0] != sha:
        raise Keep('pushed archive branch does not read back the same SHA')
    return name


def local_archive(row, state, sha, day):
    """Store sha as devcloud-archive/<day>/<dir> in the main workspace; return the branch once read back."""
    main = row['main']
    if row['kind'] == 'linked':
        target = state['common']  # the commit is already in the shared object store
    else:
        target = main
    listing = git(target, 'for-each-ref', '--format=%(refname)\t%(objectname)', 'refs/heads/devcloud-archive').stdout
    existing = dict(line.split('\t') for line in listing.splitlines())
    name, done = branch_name(row['path'], day, existing, sha)
    if not done:
        if row['kind'] == 'linked':
            git(target, 'update-ref', name, sha, '')
        else:
            git(row['path'], 'push', '--no-verify', '-q', main, f'{sha}:{name}', timeout=900)
    if git(target, 'rev-parse', '-q', '--verify', name + '^{commit}', check=False).stdout.strip() != sha:
        raise Keep('local archive branch does not read back the same SHA')
    return name


def remove(row, trees, now, processes):
    """Recheck processes and recent change, then delete through Git for linked trees."""
    path = row['path']
    latest, _ = activity(path, row['kind'], trees, files_only=True)
    reason = processes.holder(path) or ('modified within 14 days' if now - latest < IDLE else None)
    if reason:
        raise Keep('in use: ' + reason)
    state = git_state(path)
    if row['kind'] == 'linked' and state:
        # Everything is saved by now, so --force only overrides "contains changes"; a locked tree stays.
        registered = os.path.join(state['gitdir'], 'gitdir')
        target = os.path.dirname(open(registered).read().strip()) if os.path.isfile(registered) else path
        result = git(state['common'], 'worktree', 'remove', '--force', target, check=False)
        if result.returncode:
            raise Keep('git refused: ' + (' '.join(result.stderr.split()) or 'unknown'))
        return
    if state:
        git(path, 'worktree', 'prune', check=False)
        if git(path, 'worktree', 'list', '--porcelain').stdout.count('worktree ') > 1:
            raise Keep('main workspace: has linked worktrees')
    shutil.rmtree(path)


def execute(rows, trees, day, log):
    processes, taken = process_paths(), time.monotonic()
    for row in rows:
        if row['action'] not in ('delete', 'archive'):
            continue
        if time.monotonic() - taken > 60:
            processes, taken = process_paths(), time.monotonic()
        try:
            latest, _ = activity(row['path'], row['kind'], trees, files_only=True)
            reason = processes.holder(row['path']) or ('modified within 14 days' if time.time() - latest < IDLE else None)
            if reason:
                raise Keep('in use: ' + reason)
            state = git_state(row['path'])
            if state is None:
                raise Keep('Git cannot read this tree any more')
            ok, why = merged(row['path'], state)
            if (row['action'] == 'delete') != ok:
                raise Keep('state changed after plan: ' + why)
            if state['secrets']:
                row['secrets_saved'] = save_secrets(row, state, day)
            if row['action'] == 'archive':
                row['sha'] = archive_commit(row['path'], state)
                try:
                    if not state['origin']:
                        raise subprocess.SubprocessError('no origin')
                    row['branch'] = push_archive(row['path'], row['sha'], day)
                    row['stored'] = 'origin ' + redact(state['origin'])
                except (subprocess.SubprocessError, Keep) as exc:
                    row['push_error'] = redact(' '.join((getattr(exc, 'stderr', '') or str(exc)).split()))[:300]
                    row['branch'] = local_archive(row, state, row['sha'], day)
                    row['stored'] = 'local ' + (state['common'] if row['kind'] == 'linked' else row['main'])
            remove(row, trees, time.time(), processes)
            row['result'] = 'removed'
        except Keep as exc:
            row.update(result='kept', reason=str(exc))
        except (OSError, subprocess.SubprocessError) as exc:
            row.update(result='kept', reason=redact(f'failed: {exc}'))
        with log.open('a') as stream:
            stream.write(json.dumps(row) + '\n')


# --- report -----------------------------------------------------------------

def category(row):
    """Report bucket: outcome, action and the rule that decided it (without per-item details)."""
    reason = row['reason']
    reason = re.sub(r'^(in use: (?:BB thread|process)) .*', r'\1', reason)
    reason = re.sub(r'^(main workspace: BB project source) .*', r'\1', reason)
    if not reason.startswith(('in use: ', 'main workspace: ', 'merged: ')):
        reason = reason.split(':')[0]
    return ' '.join(filter(None, [row.get('result'), row['action']])) + ': ' + reason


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
        if row['action'] == 'archive':
            target = destination(row['origin']) if row.get('origin') else 'local branch in ' + row['main']
            bucket = out.setdefault(target, {'items': 0, 'bytes': 0})
            bucket['items'] += 1
            bucket['bytes'] += row.get('bytes') or 0
    return dict(sorted(out.items(), key=lambda pair: -pair[1]['bytes']))


def summarize(rows):
    out = {}
    for row in rows:
        bucket = out.setdefault(category(row), {'items': 0, 'bytes': 0})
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
        evidence = bb_evidence(time.time())
        report['bb'] = evidence['status']
        processes = process_paths()
        lap('evidence')
        trees = discover()
        lap('discover')
        rows = plan(trees, evidence, processes, time.time())
        lap('plan')
        report['tmp'] = tmp_report(tmp_items(trees))
        lap('tmp')
        if args.execute:
            execute(rows, trees, stamp[:8], state_dir / f'devcloud-sweep-{stamp}.jsonl')
            lap('execute')
        report.update(complete=True, items=rows)
    except Abort as exc:
        report.update(complete=False, error=str(exc), items=[])
    report['available_after'] = available()
    report['summary'] = summarize(report['items'])
    report['archive_destinations'] = destinations(report['items'])
    report['decide'] = sorted(({k: row.get(k) for k in ('path', 'bytes', 'reason', 'origin')}
                               for row in report['items'] if row['action'] == 'report'),
                              key=lambda r: -(r['bytes'] or 0))
    report['archived'] = [{k: row.get(k) for k in ('path', 'stored', 'branch', 'sha', 'result', 'push_error')}
                          for row in report['items'] if row.get('branch')]
    (state_dir / f'devcloud-sweep-{stamp}.json').write_text(json.dumps(report, indent=1))
    print(json.dumps({k: report[k] for k in report if k not in ('items', 'decide', 'archived')}, indent=1))
    return 0 if report['complete'] else 3


if __name__ == '__main__':
    sys.exit(main())
