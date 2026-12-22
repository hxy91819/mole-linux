#!/usr/bin/env python3
"""Clean up idle Git trees (linked worktrees and clones). Spec: docs/DEVCLOUD_GIT_SWEEP_SPEC.md.

Every Git tree found in the scan roots is judged on its own:
  in use within 14 days (file change, a process inside, or an active thread)  -> keep
  main workspace (BB project source, /data/code/<name>, has linked trees)      -> keep
  no main workspace to receive secrets or a local branch                       -> keep, report for the owner
  files gitleaks reports that are not in Git history -> copy to <main>/.local/devcloud-secrets/<day>/<dir>/
  in origin's default branch (checked live) -> delete
  otherwise commit everything to devcloud-archive/<day>/<dir> and push it to origin;
  no origin, the push fails or gitleaks finds secrets in what would be uploaded
  -> the same branch goes to the main workspace instead; then delete.
Non-Git items in tmp are never deleted; the report lists them. Preview by default; --execute acts.
Threads (BB today) are only one source of evidence: a missing or partial list never stops the round.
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


# --- in use: threads (auxiliary; BB is the source today) ----------------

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


def thread_evidence(now):
    """Working directories of threads active within 14 days, and BB project sources.
    A thread counts by where it works and when it was last active, nothing else (archived or not,
    running or not). BB is the only thread source today; missing or unreadable, the round goes on."""
    found = {'threads': Paths([]), 'sources': {}, 'status': 'complete'}
    try:
        bb = bb_command()
        threads = bb_pages(bb, 'thread', '--include-archived', '--include-hidden')
        projects = bb_json(bb, 'project', 'list')
    except Exception as exc:
        found['status'] = f'unavailable: {exc}'[:300]
        return found
    active = {}
    for thread in threads:
        last = thread.get('updatedAt') or thread.get('createdAt')
        path = thread.get('environmentPath')
        if not path or not isinstance(last, (int, float)) or now * 1000 - last >= IDLE * 1000:
            continue
        path = canonical(path)
        if last > active.get(path, (0, ''))[0]:
            when = time.strftime('%Y-%m-%d', time.localtime(last / 1000))
            active[path] = (last, f'thread {thread.get("id")} (last activity {when})')
    sources = {canonical(s['path']): 'BB project source ' + p.get('id', '')
               for p in projects if isinstance(p, dict) for s in p.get('sources') or [] if s.get('path')}
    found.update(threads=Paths(active, {path: why for path, (_, why) in active.items()}), sources=sources)
    return found


# --- in use: processes ----------------------------------------------------

def process_paths():
    """cwd, exe, open files and mapped files of every process, bound unix sockets, mounts."""
    found, resolved = {}, {}  # many processes share the same files: resolve each path once per scan
    try:
        pids = [p for p in os.listdir('/proc') if p.isdigit() and int(p) != os.getpid()]
    except OSError as exc:
        raise Abort(f'/proc unreadable: {exc}') from exc

    def add(value, pid):
        if value.startswith('/'):
            value = value.removesuffix(' (deleted)')
            if value not in resolved:
                resolved[value] = canonical(value)
            found.setdefault(resolved[value], f'process {pid}')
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
    for root in extra:  # a linked tree's gitdir counts itself, like the tree root does
        if root not in quiet_paths:
            with contextlib.suppress(OSError):
                latest = max(latest, os.lstat(root).st_mtime)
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


def gitleaks(*args, timeout=3600):
    """Findings of `gitleaks detect` with its default rules (a tree's own .gitleaks.toml applies).
    gitleaks logs a failed Git command and still exits 0, so anything on stderr is a failed scan."""
    with tempfile.TemporaryDirectory(prefix='devcloud-sweep-') as scratch:
        report = os.path.join(scratch, 'report.json')
        result = run(['gitleaks', 'detect', *args, '--no-banner', '--no-color', '--redact', '--exit-code', '0',
                      '--log-level', 'error', '--report-format', 'json', '--report-path', report],
                     cwd='/', check=False, timeout=timeout)
        if result.returncode or result.stderr.strip():
            raise subprocess.SubprocessError('gitleaks failed: ' + ' '.join(result.stderr.split())[:200])
        return json.loads(Path(report).read_text() or '[]')


def scan_secrets(path, state):
    """Set state['secrets']: files gitleaks reports whose content is not in Git history (new, modified
    or ignored), *.example templates aside. They do not count as changes: they are saved apart."""
    fresh = {rel for code, rel in state['changes'] if 'D' not in code}
    found = set()
    for finding in gitleaks('--no-git', '--source', path):
        rel = os.path.relpath(finding['File'], path)
        full = os.path.join(path, rel)
        if rel.startswith('../') or rel.endswith('.example') or os.path.islink(full) or not os.path.isfile(full):
            continue
        if rel in fresh or any(rel == e or rel.startswith(e + '/') for e in state['ignored']):
            found.add(rel)
    state['secrets'] = sorted(found)
    state['changed'] = [rel for _, rel in state['changes'] if rel not in found]


def index_tree(path, gitdir):
    """Tree of the index as it stands (staged content included), or None when Git cannot write it."""
    with tempfile.TemporaryDirectory(prefix='devcloud-sweep-') as scratch:
        index = os.path.join(scratch, 'index')
        if os.path.exists(os.path.join(gitdir, 'index')):
            shutil.copyfile(os.path.join(gitdir, 'index'), index)
        out = git(path, 'write-tree', env={'GIT_INDEX_FILE': index}, check=False)
    return out.stdout.strip() if out.returncode == 0 else None


def registration(path, gitdir, common):
    """For a linked tree: the directory its gitdir names as its worktree, when that is this very
    directory (same inode; /tmp may name /data/system-tmp) and the gitdir belongs to common."""
    if os.path.realpath(os.path.dirname(gitdir)) != os.path.realpath(os.path.join(common, 'worktrees')):
        return None
    with contextlib.suppress(OSError):
        back = Path(gitdir, 'gitdir').read_text().strip()
        listed = os.path.dirname(os.path.normpath(os.path.join(gitdir, back)))
        if os.path.samefile(listed, path):
            return listed
    return None


def git_state(path):
    """None when Git cannot use this tree (broken .git or lost gitdir). Secrets come from scan_secrets()."""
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
    clone = gitdir == common
    # A clone's local branches and stashes are its own; a linked tree's live on in its main repository.
    stashes = git(path, 'stash', 'list', '--format=%H').stdout.split() if clone else []
    branches = git(path, 'for-each-ref', '--format=%(objectname)', 'refs/heads').stdout.split() if clone else []
    origin = git(path, 'remote', 'get-url', 'origin', check=False)
    listing = git(path, 'worktree', 'list', '--porcelain').stdout.split('\n\n')
    # Other worktrees registered on a clone and still present (prunable ones are gone already).
    linked = sum(1 for entry in listing[1:] if entry.strip() and '\nprunable' not in entry) if clone else 0
    main = listing[0].split('\n', 1)[0].removeprefix('worktree ') if listing and listing[0].startswith('worktree ') else None
    return {'gitdir': gitdir, 'common': common, 'head': head, 'stashes': stashes, 'linked': linked,
            'changes': changes, 'ignored': ignored, 'changed': [rel for _, rel in changes], 'secrets': [],
            'index': index_tree(path, gitdir), 'main': canonical(main) if main else None, 'branches': branches,
            'registered': None if clone else registration(path, gitdir, common),
            'origin': origin.stdout.strip() if origin.returncode == 0 else None}


def fingerprint(state):
    """What must not change between saving a tree and deleting it."""
    return (state['head'], tuple(sorted(state['branches'])), tuple(state['stashes']), state['index'],
            tuple(state['changes']))


def root_commits(path):
    """Root commits of HEAD's history: the tree's first commit(s)."""
    out = git(path, 'rev-list', '--max-parents=0', 'HEAD', check=False, timeout=120)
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


def main_of(path):
    """Main worktree of the repository at path (itself, or the repository a linked tree belongs to)."""
    out = git(path, 'worktree', 'list', '--porcelain', check=False, timeout=120)
    first = out.stdout.split('\n', 1)[0]
    return canonical(first.removeprefix('worktree ')) if out.returncode == 0 and first.startswith('worktree ') else None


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
            if local.startswith('/') and os.path.isdir(local):
                owner = main_of(local)  # cloned from a repository on this host: its main workspace
                candidates = [owner] if owner in self.mains else []
            if not candidates:
                candidates = self.origins.get(normal_url(state['origin']), [])
        if not candidates:
            if self.roots is None:
                self.roots = {main: root_commits(main) for main in self.mains}
            mine = root_commits(path)
            candidates = [main for main, roots in self.roots.items() if mine & roots]
        candidates = [c for c in candidates if not inside(c, path) and not inside(path, c)]
        return self.rank(candidates)[0] if candidates else None


# --- Git decisions --------------------------------------------------------

def origin_default(path):
    """Live tip of origin's default branch with its objects fetched (no ref, FETCH_HEAD or reflog
    changes in the tree), or None when origin names no default branch."""
    out = git(path, 'ls-remote', '--symref', 'origin', 'HEAD', timeout=120).stdout
    ref = sha = None
    for line in out.splitlines():
        if line.startswith('ref: '):
            ref = line.split()[1]
        elif line.endswith('\tHEAD'):
            sha = line.split('\t')[0]
    if sha:
        git(path, '-c', 'gc.auto=0', '-c', 'maintenance.auto=false', 'fetch', '-q', '--no-tags',
            '--no-write-fetch-head', '--refmap=', 'origin', ref or 'HEAD', check=False, timeout=600)
    return sha


def merged(path, state):
    """Clean (secrets aside), and every local tip is in origin's default branch, checked live:
    an ancestor of it, or patch-equivalent to it without merge commits of its own."""
    if state['changed'] or state['stashes']:
        return False, 'uncommitted changes'
    tips = sorted(set(state['branches']) | ({state['head']} if state['head'] else set()))
    if not tips:
        return True, 'no commits and no changes'
    if not state['origin']:
        return False, 'no origin'
    try:
        default = origin_default(path)
    except subprocess.SubprocessError:
        return False, 'origin unreachable'
    if not default or git(path, 'cat-file', '-e', default + '^{commit}', check=False).returncode:
        return False, 'origin default branch unknown'
    state['remote_default'] = default
    pending = [tip for tip in tips if git(path, 'merge-base', '--is-ancestor', tip, default, check=False).returncode]
    if not pending:
        return True, 'in origin default branch'
    for tip in pending:
        if git(path, 'rev-list', '--merges', '--max-count=1', tip, '--not', default).stdout.strip():
            return False, 'merge commits not in origin default branch'
        if any(line.startswith('+') for line in git(path, 'cherry', default, tip).stdout.splitlines()):
            return False, 'local commits not in origin default branch'
    return True, 'patch-equivalent to origin default branch'


def decide(row, state, destinations):
    """('delete'|'archive'|'report'|'keep', reason) for an idle tree; sets row['main'] and secrets."""
    if state is None:
        return 'report', 'Git cannot read this tree (broken .git or main repository gone)'
    if row['kind'] == 'linked':
        if not state['registered']:
            return 'report', "worktree registration names another directory"
        main = state['main'] or state['common']
    else:
        if state['linked']:
            return 'keep', 'main workspace: has linked worktrees'
        main = destinations.find(row['path'], state)
        if main is None:
            return 'report', 'no main workspace found (same origin or shared root commit)'
    row['main'] = main
    scan_secrets(row['path'], state)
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
    """Why the tree is in use, or None. A thread working in the tree (or in a directory inside it) counts;
    trees nested inside a thread's directory are their own items with their own evidence."""
    return (evidence['threads'].holder(path) or processes.holder(path)
            or ('modified within 14 days' if now - latest < IDLE else None))


def recheck(row, trees, evidence):
    """in_use() again right now, with a fresh process scan; Git metadata this round wrote is not activity."""
    latest, _ = activity(row['path'], row['kind'], trees, files_only=True)
    return in_use(row['path'], evidence, process_paths(), latest, time.time())


def tmp_report(items):
    """Every non-Git tmp entry with its size, largest first; listed for the owner, never deleted."""
    rows = []
    for path in items:
        with contextlib.suppress(OSError):
            latest, size = walk(path)
            rows.append({'path': path, 'bytes': size, 'modified': time.strftime('%Y-%m-%d', time.localtime(latest))})
    rows.sort(key=lambda r: -r['bytes'])
    return {'items': len(rows), 'bytes': sum(r['bytes'] for r in rows), 'top': rows[:TOP], 'list': rows}


# --- act --------------------------------------------------------------------

def save_secrets(row, state, day):
    """Copy secret files to <main>/.local/devcloud-secrets/<day>/<dir>/ (0600), verify, return the dir.
    A .gitignore of `*` keeps the whole secrets directory out of the main workspace's Git."""
    root = os.path.join(row['main'], SECRETS_DIR)
    target = os.path.join(root, day, re.sub(r'[^A-Za-z0-9._-]+', '-', os.path.basename(row['path'])) or 'tree')
    if os.path.exists(target):
        target += '-' + hashlib.sha256(row['path'].encode()).hexdigest()[:8]
    os.makedirs(root, mode=0o700, exist_ok=True)
    if not os.path.exists(os.path.join(root, '.gitignore')):
        Path(root, '.gitignore').write_text('*\n')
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


ARCHIVE_ENV = dict(GIT_AUTHOR_NAME='devcloud-sweep', GIT_AUTHOR_EMAIL='devcloud-sweep@localhost',
                   GIT_COMMITTER_NAME='devcloud-sweep', GIT_COMMITTER_EMAIL='devcloud-sweep@localhost',
                   GIT_AUTHOR_DATE='@0 +0000', GIT_COMMITTER_DATE='@0 +0000', GIT_LITERAL_PATHSPECS='1')


def drop_secrets(path, state, env):
    """Take secrets out of the index named by env: tracked ones go back to HEAD, new ones are left out."""
    if not state['secrets']:
        return
    git(path, 'rm', '--cached', '-q', '--ignore-unmatch', '--pathspec-from-file=-', '--pathspec-file-nul',
        env=env, input='\0'.join(state['secrets']) + '\0')
    tracked = [rel for rel in state['secrets'] if state['head'] and
               git(path, 'cat-file', '-e', f'{state["head"]}:{rel}', check=False).returncode == 0]
    if tracked:
        git(path, 'reset', '-q', state['head'], '--pathspec-from-file=-', '--pathspec-file-nul',
            env=env, input='\0'.join(tracked) + '\0')


def archive_commit(path, state):
    """A commit of the working tree (tracked and untracked, not ignored, no secrets). Its parents keep HEAD,
    the staged index when it differs from HEAD, and a clone's other branches and stashes. Repeatable."""
    if state['index'] is None:
        raise Keep('the index cannot be saved (unresolved conflicts?)')
    head = state['head']
    head_tree = git(path, 'rev-parse', head + '^{tree}').stdout.strip() if head else \
        git(path, 'mktree', input='').stdout.strip()
    with tempfile.TemporaryDirectory(prefix='devcloud-sweep-') as scratch:
        env = dict(ARCHIVE_ENV, GIT_INDEX_FILE=os.path.join(scratch, 'index'))
        if os.path.exists(os.path.join(state['gitdir'], 'index')):
            shutil.copyfile(os.path.join(state['gitdir'], 'index'), env['GIT_INDEX_FILE'])
        drop_secrets(path, state, env)
        staged = git(path, 'write-tree', env=env).stdout.strip()
        git(path, 'add', '-A', env=env)
        drop_secrets(path, state, env)
        tree = git(path, 'write-tree', env=env).stdout.strip()
    parents = [head] if head else []
    if staged != head_tree:
        parents.append(git(path, 'commit-tree', staged, *(('-p', head) if head else ()),
                           '-m', 'devcloud-sweep index of ' + path, env=ARCHIVE_ENV).stdout.strip())
    parents += sorted(set(state['branches']) - {head}) + state['stashes']
    if head and tree == head_tree and parents == [head]:
        return head
    return git(path, 'commit-tree', tree, *(arg for sha in parents for arg in ('-p', sha)),
               '-m', 'devcloud-sweep archive of ' + path, env=ARCHIVE_ENV).stdout.strip()


def upload_findings(path, sha, base):
    """gitleaks findings in the commits pushing sha would upload: everything not in base (origin's
    default branch). -m makes gitleaks read merge commits (stashes, the archive commit) too."""
    return gitleaks('--source', path, '--log-opts', f'-m {sha}' + (f' --not {base}' if base else ''))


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


def remote_refs(path, url, pattern):
    lines = git(path, 'ls-remote', url, pattern, timeout=120).stdout.splitlines()
    return {ref: sha for sha, ref in (line.split('\t', 1) for line in lines)}


def push_archive(path, sha, day):
    """Push sha to origin as devcloud-archive/<day>/<dir>; return the branch once every push URL reads it back."""
    urls = git(path, 'remote', 'get-url', '--push', '--all', 'origin').stdout.split()
    if not urls:
        raise subprocess.SubprocessError('origin has no push URL')
    name, done = branch_name(path, day, remote_refs(path, urls[0], 'refs/heads/devcloud-archive/*'), sha)
    if not done:
        git(path, 'push', '--no-verify', '-q', 'origin', f'{sha}:{name}', timeout=900)
    for url in urls:
        if remote_refs(path, url, name).get(name) != sha:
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


def remove(row, trees, saved, evidence):
    """Delete a saved tree once it is still unused right now and unchanged since it was saved."""
    path = row['path']
    reason = recheck(row, trees, evidence)
    if reason:
        raise Keep('in use: ' + reason)
    state = git_state(path)
    if state is None:
        raise Keep('Git cannot read this tree any more')
    if fingerprint(state) != fingerprint(saved):
        raise Keep('changed after it was saved')
    if row['kind'] == 'linked':
        if not state['registered']:
            raise Keep('worktree registration names another directory')
        # Everything is saved by now, so --force only overrides "contains changes"; a locked tree stays.
        result = git(state['common'], 'worktree', 'remove', '--force', state['registered'], check=False)
        if result.returncode:
            raise Keep('git refused: ' + (' '.join(result.stderr.split()) or 'unknown'))
        return
    if canonical(git(path, 'rev-parse', '--show-toplevel').stdout.strip()) != path:
        raise Keep('not the top of its repository')
    git(path, 'worktree', 'prune', check=False)
    if git(path, 'worktree', 'list', '--porcelain').stdout.count('worktree ') > 1:
        raise Keep('main workspace: has linked worktrees')
    shutil.rmtree(path)


def execute(rows, trees, day, log):
    evidence = thread_evidence(time.time())  # read again: planning takes a while
    for row in rows:
        if row['action'] not in ('delete', 'archive'):
            continue
        try:
            reason = recheck(row, trees, evidence)
            if reason:
                raise Keep('in use: ' + reason)
            state = git_state(row['path'])
            if state is None:
                raise Keep('Git cannot read this tree any more')
            if row['kind'] == 'linked' and not state['registered']:
                raise Keep('worktree registration names another directory')
            scan_secrets(row['path'], state)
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
                    if upload_findings(row['path'], row['sha'], state.get('remote_default')):
                        raise Keep('gitleaks found secrets in the commits to upload')
                    row['branch'] = push_archive(row['path'], row['sha'], day)
                    row['stored'] = 'origin ' + redact(state['origin'])
                except (subprocess.SubprocessError, Keep) as exc:
                    row['push_error'] = redact(' '.join((getattr(exc, 'stderr', '') or str(exc)).split()))[:300]
                    row['branch'] = local_archive(row, state, row['sha'], day)
                    row['stored'] = 'local ' + (state['common'] if row['kind'] == 'linked' else row['main'])
            remove(row, trees, state, evidence)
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
    reason = re.sub(r'^(in use: (?:thread|process)) .*', r'\1', reason)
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
        if not shutil.which('gitleaks'):
            raise Abort('gitleaks not found: secrets cannot be told apart')
        evidence = thread_evidence(time.time())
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
            execute(rows, trees, time.strftime('%Y%m%d'), state_dir / f'devcloud-sweep-{stamp}.jsonl')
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
    shown = {k: report[k] for k in report if k not in ('items', 'decide', 'archived')}
    if 'tmp' in shown:
        shown['tmp'] = {k: v for k, v in shown['tmp'].items() if k != 'list'}
    print(json.dumps(shown, indent=1))
    return 0 if report['complete'] else 3


if __name__ == '__main__':
    sys.exit(main())
