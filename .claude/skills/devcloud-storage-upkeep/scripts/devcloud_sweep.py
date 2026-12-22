#!/usr/bin/env python3
"""Clean up idle Git trees and tmp. The confirmed flowchart: docs/DEVCLOUD_GIT_SWEEP_SPEC.md.

One rule, for what nobody used for 14 days (in tmp: no file change; elsewhere also no process inside and no
active thread):
  not Git                                   -> delete in tmp (/tmp, /var/tmp), leave alone elsewhere
  Git, in origin's default branch (checked live) -> delete
  Git, anything else -> commit everything to devcloud-archive/<day>/<dir>, then delete once it is stored in
    origin, else (no permission, or an organization in FORK_ONLY) the owner's GitHub fork,
    else (no remote, or gitleaks finds secrets in it) a branch of the main workspace,
    else in tmp delete anyway, elsewhere keep and report for the owner.
    A failure that may pass (network, full disk) keeps it for the next round.
Submodules are saved first, innermost first. Files gitleaks reports that are not in Git history are copied to
<main>/.local/devcloud-secrets/<day>/<dir>/. Main workspaces (/data/code/<name>, or a linked tree on disk
belongs to it) stay; a repository other trees need stays as long as they do.
Preview by default; --execute acts. Threads (BB today) are only one source of evidence: a missing or
partial list never stops the round.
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
TMP_KEEP = 'systemd-private-'
# Other tools' stores and data (sessions, memories, trash, services, other users): not ours to clean.
# Whole subtrees; `find -path` globs.
SKIP_PATHS = ['/proc', '/sys', '/dev', '/run', '/var/lib', '/data/docker',
              '/root/.cache', '/root/.npm', '/root/.cargo/registry', '/root/.cargo/git', '/root/go/pkg/mod',
              '/data/root-dev-cache/go-pkg-mod',
              '/root/.pyenv', '/root/.tmux', '/root/.codebuddy', '/root/.factory', '/root/.agentflow',
              '/root/.deepseek', '/root/.codexl', '/root/.codexm', '/root/.codexb', '/root/.codex-profiles',
              '/root/.gemini', '/root/.copilot',
              '/root/.bb', '/data/bb-data', '/data/codex',
              '/root/.local/state', '/data/.Trash-0',
              '/data/opencraft-cd', '/data/home/*']
SKIP_NAMES = ['node_modules', '.pnpm-store', '.venv', 'site-packages']
SECRETS_DIR = '.local/devcloud-secrets'
STATE = Path('/root/.local/state/devcloud-storage-upkeep')
BB_PAGE = 500
FORK_WAIT = 12  # times 5 s
# GitHub organizations that never get an archive branch, permission or not: the owner's fork does.
FORK_ONLY = {'openclaw'}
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


# A partial clone fetches what it lacks on its own, and Git then tidies the tree, which looks like use.
NO_GC = {'GIT_CONFIG_COUNT': '2', 'GIT_CONFIG_KEY_0': 'gc.auto', 'GIT_CONFIG_VALUE_0': '0',
         'GIT_CONFIG_KEY_1': 'maintenance.auto', 'GIT_CONFIG_VALUE_1': 'false'}


def run(args, cwd=None, check=True, timeout=600, env=None, input=None):
    base = {k: v for k, v in os.environ.items() if k not in GIT_LOCAL_ENV}
    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout, input=input,
                            env=dict(base, GIT_TERMINAL_PROMPT='0', GIT_OPTIONAL_LOCKS='0', LC_ALL='C', **NO_GC, **(env or {})))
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
    """(rows, None) for the whole list, or (the rows read so far, error) when a page fails."""
    rows = {}
    try:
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
                return list(rows.values()), None
    except Exception as exc:
        return list(rows.values()), exc


def thread_evidence(now):
    """Working directories of threads active within 14 days.
    A thread counts by where it works and when it was last active, nothing else (archived or not,
    running or not). BB is the only thread source today; missing or unreadable, the round goes on
    with whatever was read."""
    found = {'threads': Paths([]), 'status': 'complete'}
    try:
        bb = bb_command()
    except Exception as exc:
        found['status'] = f'unavailable: {exc}'[:300]
        return found
    threads, error = bb_pages(bb, 'thread', '--include-archived', '--include-hidden')
    if error:
        found['status'] = f'partial: thread list: {error}'[:300]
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
    found['threads'] = Paths(active, {path: why for path, (_, why) in active.items()})
    return found


# --- in use: processes ----------------------------------------------------

def mount_table(text):
    """(device, root inside its filesystem, mount point) for each line of a mountinfo file."""
    unescape = lambda field: re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), field)  # noqa: E731
    return [(parts[2], unescape(parts[3]), unescape(parts[4]))
            for parts in (line.split() for line in text.splitlines()) if len(parts) > 4]


def host_view(host, foreign, visible=None):
    """Mount points of another mount namespace (a container) as host paths: [(point, host path)], longest
    point first. A mount is the same filesystem directory the host mounts somewhere (a bind mount or a
    volume); a container's own overlay root or tmpfs has no host path and is left out. Of mounts stacked
    on one point only the last (the one on top) is seen; visible(point, host path) confirms the process
    sees that very directory there."""
    top = {}
    for device, root, point in foreign:
        best = None
        for host_device, host_root, host_point in host:
            if host_device == device and inside(root, host_root) and (best is None or len(host_root) < len(best[0])):
                best = (host_root, host_point)
        top[point] = None  # a later mount on the same point hides an earlier one
        if best:
            rest = root if best[0] == '/' else root[len(best[0]):]
            top[point] = os.path.normpath(best[1] + '/' + rest)
    view = [(point, path) for point, path in top.items() if path and (visible is None or visible(point, path))]
    return sorted(view, key=lambda pair: -len(pair[0]))


def translate(view, path):
    """A path seen inside another mount namespace, as the host path, or None."""
    for point, host in view:
        if inside(path, point):
            return os.path.normpath(host + '/' + (path if point == '/' else path[len(point):]))
    return None


def process_paths():
    """cwd, exe, open files and mapped files of every process, bound unix sockets, mounts. A process in
    another mount namespace (a container) names paths as it sees them; they also count as host paths."""
    found, resolved = {}, {}  # many processes share the same files: resolve each path once per scan
    try:
        pids = [p for p in os.listdir('/proc') if p.isdigit() and int(p) != os.getpid()]
        own = os.stat('/proc/self/ns/mnt').st_ino
        host = mount_table(Path('/proc/self/mountinfo').read_text())
    except OSError as exc:
        raise Abort(f'/proc unreadable: {exc}') from exc
    views = {}

    def same(pid):
        def visible(point, path):
            with contextlib.suppress(OSError):
                return os.path.samefile(f'/proc/{pid}/root' + point, path)
            return False
        return visible

    def add(value, why):
        if value not in resolved:
            resolved[value] = canonical(value)
        found.setdefault(resolved[value], why)

    def note(value, pid, view):
        if value.startswith('/'):
            value = value.removesuffix(' (deleted)')
            add(value, f'process {pid}')
            mapped = translate(view, value) if view else None
            if mapped:
                add(mapped, f'process {pid} (container)')
    for pid in pids:
        base = f'/proc/{pid}'
        try:
            namespace = os.stat(f'{base}/ns/mnt').st_ino
            if namespace != own and namespace not in views:
                views[namespace] = host_view(host, mount_table(Path(f'{base}/mountinfo').read_text()), same(pid))
                for _, path in views[namespace]:
                    add(path, f'process {pid} (container mount)')
            view = views.get(namespace)
            for name in ('cwd', 'exe'):
                with contextlib.suppress(FileNotFoundError):
                    note(os.readlink(f'{base}/{name}'), pid, view)
            for fd in os.listdir(f'{base}/fd'):
                with contextlib.suppress(FileNotFoundError):
                    note(os.readlink(f'{base}/fd/{fd}'), pid, view)
            for line in Path(f'{base}/maps').read_text().splitlines():
                parts = line.split(None, 5)
                if len(parts) == 6:
                    note(parts[5], pid, view)
        except (FileNotFoundError, ProcessLookupError):
            continue  # the process exited during the scan
        except OSError as exc:
            raise Abort(f'/proc scan failed at {base}: {exc}') from exc
    try:
        sockets = Path('/proc/net/unix').read_text().splitlines()[1:]
    except OSError as exc:
        raise Abort(f'/proc scan failed: {exc}') from exc
    for line in sockets:
        parts = line.split()
        if len(parts) == 8:
            note(parts[7], 'socket', None)
    for _, _, point in host:
        if point != '/':
            add(point, 'mount point')
    return Paths(found, found)


# --- in use: recent change ------------------------------------------------

def walk(path, extra=(), skip=()):
    """Latest mtime and allocated bytes. Git object stores (.git/objects, and a submodule's under
    .git/modules) count as bytes, not as activity: fetching or hashing for the merge check writes or
    freshens objects there, also through hard links shared with local clones."""
    info = os.lstat(path)
    if not os.path.isdir(path) or os.path.islink(path):
        return info.st_mtime, info.st_blocks * 512
    latest, size, seen = info.st_mtime, info.st_blocks * 512, set()
    for root in extra:  # a linked tree's gitdir counts itself, like the tree root does
        with contextlib.suppress(OSError):
            latest = max(latest, os.lstat(root).st_mtime)
    stack = [(path, False), *((e, False) for e in extra)]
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
            hidden = muted or (entry.name == 'objects' and '/.git/' in current + '/')
            if not hidden:
                latest = max(latest, info.st_mtime)
            if entry.is_dir(follow_symlinks=False) and entry.path not in skip:
                stack.append((entry.path, hidden))
    return latest, size


def activity(path, kind, trees):
    """walk() plus a linked tree's own gitdir (index, HEAD, reflog); nested trees are their own items,
    submodules belong to the tree. trees: {path: kind}.
    The sweep itself writes only Git objects into a tree (fetch, archive commits; pushes go to URLs,
    so no tracking refs), which keeps the same check valid right before deleting."""
    extra = []
    if kind == 'linked':
        probe = git(path, 'rev-parse', '--absolute-git-dir', check=False)
        extra = [probe.stdout.strip()] if probe.returncode == 0 else []
    return walk(path, extra, {t for t in trees if t != path and inside(t, path) and trees[t] != 'submodule'})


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
                # A submodule checkout: its own repository inside the parent, whose archive records only a
                # commit id. Handled with the parent, innermost first.
                kind = 'submodule'
            elif '/worktrees/' not in gitdir:
                kind = 'clone'
        trees[canonical(tree)] = kind
    return trees


def tmp_item(path):
    """The top-level tmp entry path is or lies in, or None outside tmp."""
    for root in TMP_ROOTS:
        root = canonical(root)
        if path != root and inside(path, root):
            return root + '/' + path[len(root) + 1:].split('/')[0]
    return None


def tmp_items():
    """Every top-level entry of tmp; a symlink is itself, not its target."""
    items = []
    for root in TMP_ROOTS:
        with contextlib.suppress(FileNotFoundError):
            items += [os.path.join(canonical(root), entry.name) for entry in os.scandir(root)]
    return sorted(items)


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
        try:
            findings = json.loads(Path(report).read_text())
        except (OSError, ValueError) as exc:
            raise subprocess.SubprocessError(f'gitleaks wrote no readable report: {exc}') from exc
        if not isinstance(findings, list) or not all(isinstance(f, dict) and isinstance(f.get('File'), str)
                                                     for f in findings):
            raise subprocess.SubprocessError('gitleaks report is not a list of findings')
        return findings


def scan_secrets(path, state):
    """Set state['secrets']: files gitleaks reports whose content is not in Git history (new, modified
    or ignored; compared by content), *.example templates aside. They are saved apart and kept out of
    the archive branch."""
    fresh = {rel for code, rel in content_status(path, state) if 'D' not in code}
    found = set()
    for finding in gitleaks('--no-git', '--source', path):
        rel = os.path.relpath(finding['File'], path)
        full = os.path.join(path, rel)
        if rel.startswith('../') or rel.endswith('.example') or os.path.islink(full) or not os.path.isfile(full):
            continue
        if rel in fresh or any(rel == e or rel.startswith(e + '/') for e in state['ignored']):
            found.add(rel)
    state['secrets'] = sorted(found)


EMPTY_TREE = '4b825dc642cb6eb9a060e54bf8d69288fbee4904'


def scratch_index(path, state, base, env):
    """Fill the index env names with tree `base`: no cached stat data or flags, so Git compares every file
    by content, except that sparse-checkout entries not on disk keep their skip-worktree bit (Git leaves
    them out on purpose: no deletion)."""
    git(path, 'read-tree', base, env=env)
    if state['sparse']:
        git(path, 'update-index', '--skip-worktree', '-z', '--stdin', env=env, input='\0'.join(state['sparse']) + '\0')


def scratch_tree(path, state, base, add=False):
    """Tree built in a scratch index from tree `base`, secrets taken out (back to HEAD's version, or left
    out). With add, the working tree goes in too: tracked and untracked (outside a sparse checkout's cone
    as well), not ignored, every file hashed afresh."""
    with tempfile.TemporaryDirectory(prefix='devcloud-sweep-') as scratch:
        env = dict(ARCHIVE_ENV, GIT_INDEX_FILE=os.path.join(scratch, 'index'))
        scratch_index(path, state, base, env)
        if add:
            git(path, 'add', '-A', '--sparse', env=env)
        secrets = state['secrets'] if add else [rel for rel in state['secrets'] if staged_secret(path, state, rel)]
        if secrets:
            git(path, 'rm', '--cached', '-q', '--ignore-unmatch', '--pathspec-from-file=-', '--pathspec-file-nul',
                env=env, input='\0'.join(secrets) + '\0')
            tracked = [rel for rel in secrets if state['head'] and
                       git(path, 'cat-file', '-e', f'{state["head"]}:{rel}', check=False).returncode == 0]
            if tracked:
                git(path, 'reset', '-q', state['head'], '--pathspec-from-file=-', '--pathspec-file-nul',
                    env=env, input='\0'.join(tracked) + '\0')
        return git(path, 'write-tree', env=env).stdout.strip()


def staged_secret(path, state, rel):
    """True when the index holds the secret itself (what `git add` makes of the file), not another version."""
    staged = git(path, 'rev-parse', '-q', '--verify', f'{state["index"]}:{rel}', check=False).stdout.strip()
    return bool(staged) and staged == git(path, 'hash-object', '--', rel).stdout.strip()


def contents(path, state):
    """Set the trees that must hold everything a tree has (secrets aside): 'staged' is the index (a staged
    secret taken out; another staged version of a secret file stays), 'work' the working tree."""
    state['staged'] = scratch_tree(path, state, state['index'])
    state['work'] = scratch_tree(path, state, state['index'], add=True)


def content_status(path, state):
    """(code, path) of what differs from HEAD in the index or the working tree, compared by content:
    `git status` on a scratch index (scratch_index()), so an edit hidden by assume-unchanged or a kept
    mtime still shows. A submodule shows only when it is at another commit: its own content is judged
    in its own repository. Writes nothing; computed once per state."""
    if 'status' not in state:
        with tempfile.TemporaryDirectory(prefix='devcloud-sweep-') as scratch:
            env = {'GIT_INDEX_FILE': os.path.join(scratch, 'index')}
            scratch_index(path, state, state['index'], env)
            state['status'] = porcelain(git(path, 'status', '--porcelain=v1', '-z', '--untracked-files=all',
                                            '--ignore-submodules=dirty', env=env).stdout)
    return state['status']


def beyond_head(path, state):
    """Paths whose index or working-tree content differs from HEAD, secrets aside."""
    secrets = set(state['secrets'])
    return [rel for code, rel in content_status(path, state) if rel not in secrets
            or (code[0] not in ' ?!' and not staged_secret(path, state, rel))]


def index_tree(path, gitdir):
    """Tree of the index as it stands (staged content included), or None when Git cannot write it."""
    with tempfile.TemporaryDirectory(prefix='devcloud-sweep-') as scratch:
        index = os.path.join(scratch, 'index')
        if os.path.exists(os.path.join(gitdir, 'index')):
            shutil.copyfile(os.path.join(gitdir, 'index'), index)
        out = git(path, 'write-tree', env={'GIT_INDEX_FILE': index}, check=False)
    if 'No space left on device' in out.stderr:
        raise OSError(out.stderr.strip())  # the disk's fault, not the tree's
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


def local_origin(path, origin):
    """The directory a local origin names (absolute, or relative to the tree), or None for a remote one."""
    local = origin.removeprefix('file://')
    # Not scheme:// and not scp-style host:path.
    return None if re.match(r'^[a-z][a-z0-9+.-]*://|^[^/]+:', local) else canonical(os.path.join(path, local))


def usable_origin(path):
    """origin's URL; one in tmp, or a bundle file, is no place to keep anything, so it counts as none."""
    probe = git(path, 'remote', 'get-url', 'origin', check=False)
    origin = probe.stdout.strip() if probe.returncode == 0 else None
    local = local_origin(path, origin) if origin else None
    return None if local and (tmp_item(local) or os.path.isfile(local)) else origin


def git_state(path):
    """None when Git cannot use this tree (broken .git or lost gitdir). Secrets come from scan_secrets()."""
    probe = git(path, 'rev-parse', '--absolute-git-dir', check=False)
    if probe.returncode:
        return None
    gitdir = probe.stdout.strip()
    common = git(path, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip()
    head = git(path, 'rev-parse', '-q', '--verify', 'HEAD^{commit}', check=False).stdout.strip() or None
    sparse = [entry[2:] for entry in git(path, 'ls-files', '-t', '-z').stdout.split('\0')
              if entry.startswith('S ') and not os.path.lexists(os.path.join(path, entry[2:]))]
    # Ignored files are not changes, but a .env is usually ignored; ignored directories stay collapsed.
    ignored = [e.rstrip('/') for e in git(path, 'ls-files', '-z', '--others', '--ignored', '--exclude-standard',
                                          '--directory').stdout.split('\0') if e]
    clone = gitdir == common
    # A clone's local branches and stashes are its own; a linked tree's live on in its main repository.
    stashes = git(path, 'stash', 'list', '--format=%H').stdout.split() if clone else []
    refs = git(path, 'for-each-ref', '--format=%(refname) %(objectname)', 'refs/heads').stdout.splitlines() if clone else []
    listing = git(path, 'worktree', 'list', '--porcelain').stdout.split('\n\n')
    # Other worktrees registered on a clone and still present (prunable ones are gone already).
    linked = sum(1 for entry in listing[1:] if entry.strip() and '\nprunable' not in entry) if clone else 0
    main = listing[0].split('\n', 1)[0].removeprefix('worktree ') if listing and listing[0].startswith('worktree ') else None
    head_tree = git(path, 'rev-parse', head + '^{tree}').stdout.strip() if head else EMPTY_TREE
    return {'gitdir': gitdir, 'common': common, 'head': head, 'head_tree': head_tree, 'stashes': stashes,
            'linked': linked, 'sparse': sparse, 'ignored': ignored, 'secrets': [], 'refs': sorted(refs),
            'branches': sorted({line.rsplit(' ', 1)[1] for line in refs}),
            'index': index_tree(path, gitdir), 'main': canonical(main) if main else None,
            'registered': None if clone else registration(path, gitdir, common),
            'origin': usable_origin(path)}


def fingerprint(path, state):
    """Everything that must not change between saving a tree and deleting it: where its Git data lives,
    HEAD, branches, stashes, index, the content of the working tree and of each secret file."""
    secrets = tuple((rel, hashlib.sha256(Path(path, rel).read_bytes()).hexdigest()) for rel in state['secrets'])
    return tuple(json.dumps(state.get(key), sort_keys=True) for key in
                 ('gitdir', 'common', 'registered', 'origin', 'head', 'refs', 'stashes', 'index', 'staged',
                  'work', 'ignored')) + secrets


def root_commits(path):
    """Root commits of HEAD's history: the tree's first commit(s)."""
    out = git(path, 'rev-list', '--max-parents=0', 'HEAD', check=False, timeout=120)
    return set(out.stdout.split()) if out.returncode == 0 else set()


def normal_url(url):
    return destination(url).lower() if url else None


# --- main workspaces and what other trees need ---------------------------

def common_dir(tree):
    """The Git directory a tree's own data lives in (its main repository's, for a linked tree), read
    from the .git marker and the gitdir it names, or None. No Git command: it holds for broken trees too."""
    marker = os.path.join(tree, '.git')
    with contextlib.suppress(OSError):
        if os.path.isdir(marker):
            return canonical(marker)
        gitdir = os.path.normpath(os.path.join(tree, Path(marker).read_text().strip().removeprefix('gitdir: ')))
        with contextlib.suppress(FileNotFoundError):
            return canonical(os.path.join(gitdir, Path(gitdir, 'commondir').read_text().strip()))
        if os.path.basename(os.path.dirname(gitdir)) == 'worktrees':
            return canonical(os.path.dirname(os.path.dirname(gitdir)))
        return canonical(gitdir)
    return None


def needs(trees):
    """[(directory, tree)]: what each tree needs outside itself: the Git directory a linked tree belongs
    to (by its own .git file, also when Git lists it as prunable) and the object stores it borrows
    (objects/info/alternates). Deleting such a directory breaks the tree."""
    out = []
    for path, kind in trees.items():
        common = common_dir(path)
        if not common:
            continue
        if kind == 'linked':
            out.append((common, path))
        objects = os.path.join(common, 'objects')
        with contextlib.suppress(OSError):
            for line in Path(objects, 'info', 'alternates').read_text().splitlines():
                line = line.strip()
                if line and not line.startswith('#'):
                    out.append((canonical(os.path.join(objects, line)), path))
    return [(directory, path) for directory, path in out if not inside(directory, path)]


def needers(root, needed):
    """The trees outside root that need something inside it."""
    return sorted({tree for directory, tree in needed if inside(directory, root) and not inside(tree, root)})


def main_workspaces(trees):
    """Clones that receive secrets and local branches, and are never cleaned themselves: top-level
    repositories of /data/code, and repositories a linked worktree on disk belongs to (by the worktree's
    own .git file, also when Git's record of it names another directory). Never one in tmp."""
    used = {common_dir(path) for path, kind in trees.items() if kind == 'linked'}
    found = {}
    for path, kind in trees.items():
        if kind != 'clone' or tmp_item(path):
            continue
        reason = None
        if os.path.dirname(path) == CODE_ROOT:
            reason = 'top-level repository of ' + CODE_ROOT
        elif common_dir(path) in used:
            reason = 'has linked worktrees'
        else:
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
            local = local_origin(path, state['origin'])
            if local and os.path.isdir(local):
                owner = main_of(local)  # cloned on this host: its main workspace
                candidates = [owner] if owner in self.mains else []
            if not candidates:
                candidates = self.origins.get(normal_url(state['origin']), [])
        if not candidates:
            if self.roots is None:
                self.roots = {main: root_commits(main) for main in self.mains}
            mine = root_commits(path)  # the same first commit(s): equal sets, so a merged-in history is no match
            candidates = [main for main, roots in self.roots.items() if mine and mine == roots]
        return self.rank(candidates)[0] if candidates else None


# --- Git decisions --------------------------------------------------------

def origin_default(path):
    """(tip, named) of origin's HEAD, checked live, with its objects fetched (no ref, FETCH_HEAD or reflog
    changes in the tree); named when HEAD names a branch, the default branch. (None, False) when origin
    has no HEAD."""
    out = git(path, 'ls-remote', '--symref', 'origin', 'HEAD', timeout=120).stdout
    ref = sha = None
    for line in out.splitlines():
        value, _, name = line.partition('\t')
        if name != 'HEAD':  # a clone as origin also answers with its own refs/remotes/*/HEAD
            continue
        if value.startswith('ref: '):
            ref = value.removeprefix('ref: ')
        else:
            sha = value
    if sha:
        git(path, 'fetch', '-q', '--no-tags',
            '--no-write-fetch-head', '--refmap=', 'origin', ref or 'HEAD', check=False, timeout=600)
    return sha, bool(ref and ref.startswith('refs/heads/'))


def merged(path, state):
    """Nothing beyond HEAD (index and working tree equal HEAD, secrets aside; no stash), and every local
    tip is in origin's default branch, checked live. A HEAD that names no branch is no default branch:
    nothing counts as merged into it."""
    if state['stashes'] or beyond_head(path, state):
        return False, 'uncommitted changes'
    tips = sorted(set(state['branches']) | ({state['head']} if state['head'] else set()))
    if not tips:
        return True, 'no commits and no changes'
    if not state['origin']:
        return False, 'no origin'
    try:
        default, named = origin_default(path)
    except subprocess.SubprocessError:
        return False, 'origin unreachable'
    if not named or git(path, 'cat-file', '-e', default + '^{commit}', check=False).returncode:
        return False, 'origin default branch unknown'
    if any(git(path, 'merge-base', '--is-ancestor', tip, default, check=False).returncode for tip in tips):
        return False, 'commits not in origin default branch'
    return True, 'in origin default branch'


def decide(row, state, destinations):
    """('delete'|'archive'|'report'|'keep', reason) for one idle tree; sets row['main'] and secrets.
    A main workspace is only needed for secrets, and for an archive that has no remote to go to."""
    if state is None:
        return 'report', UNREADABLE
    if row['kind'] == 'linked' and not state['registered']:
        return 'report', 'worktree registration names another directory'
    if state['linked'] and not row.get('tmp'):
        return 'keep', 'main workspace: has linked worktrees'
    main = (state['main'] or state['common']) if row['kind'] == 'linked' else None
    if main is None or tmp_item(main):  # nothing is stored in tmp
        main = destinations.find(row['path'], state)
    row['main'] = main
    if state['index'] is None:
        return 'report', UNWRITABLE_INDEX
    scan_secrets(row['path'], state)
    if state['secrets']:
        row['secrets'] = len(state['secrets'])
    ok, why = merged(row['path'], state)
    if main is None and not (ok or state['origin']):
        return 'report', 'no remote and no main workspace'
    if main is None and state['secrets'] and not row.get('tmp'):
        return 'report', NO_MAIN_FOR_SECRETS
    return ('delete', 'merged: ' + why) if ok else ('archive', why)


def judge(item, destinations):
    """decide() on the tree as it is now; a tree Git fails on (lost objects, a broken .git) is reported."""
    try:
        state = git_state(item['path'])
        item['action'], item['reason'] = decide(item, state, destinations)
        if state and state['origin']:
            item['origin'] = redact(state['origin'])
    except subprocess.CalledProcessError as exc:
        item.update(action='report', reason=git_failure(exc, 'Git cannot read this tree: '))


def parts(row):
    """The Git trees a row stands for, in the order they are saved: submodules or the trees in a tmp item,
    innermost first, then the row's own tree."""
    return row.get('subs', []) + ([] if row['kind'] == 'tmp' else [row])


def own(item):
    """What the tree itself needs: a merged tree with an unmerged submodule is an 'archive' row."""
    return item.get('own', item['action'])


def innermost_first(paths):
    return sorted(paths, key=lambda path: (-path.count('/'), path))


def plan(trees, evidence, processes, now):
    needed = needs(trees)
    mains = main_workspaces(trees)
    destinations = Destinations(mains)
    rows = []
    todo = sorted(((path, kind) for path, kind in trees.items() if not tmp_item(path) and kind != 'submodule'),
                  key=lambda pair: (pair[1] != 'linked', -pair[0].count('/')))
    for done, (path, kind) in enumerate(todo):
        if done and done % 200 == 0:
            print(f'devcloud-sweep: planned {done}/{len(todo)} Git trees', file=sys.stderr, flush=True)
        row = {'path': path, 'kind': kind}
        inner = [t for t in trees if t != path and inside(t, path)]
        try:
            latest, row['bytes'] = activity(path, kind, trees)  # before any Git command runs here
            reason = in_use(path, evidence, processes, latest, now)
            if reason:
                row.update(action='keep', reason='in use: ' + reason)
            elif path in mains:
                row.update(action='keep', reason='main workspace: ' + mains[path])
            elif any(trees[t] != 'submodule' for t in inner):
                row.update(action='keep', reason='contains another Git tree')
            elif needers(path, needed):
                row.update(action='report', reason='another Git tree uses its objects: ' + needers(path, needed)[0])
            else:
                judge(row, destinations)
                if inner and row['action'] in ('delete', 'archive'):
                    judge_submodules(row, inner, destinations)
        except (OSError, subprocess.SubprocessError) as exc:
            row.update(action='keep', reason=redact(f'unreadable: {exc}'))
        rows.append(row)
    return rows + plan_tmp(trees, needed, destinations, now)


def judge_submodules(row, inner, destinations):
    """Judge each checked-out submodule on its own; one that cannot be saved puts the whole tree on the
    owner's list."""
    row['own'], row['subs'] = row['action'], []
    for path in innermost_first(inner):
        item = {'path': path, 'kind': 'submodule'}
        judge(item, destinations)
        row['subs'].append(item)
        if item['action'] not in ('delete', 'archive'):
            row.update(action='report', reason=f'submodule {os.path.relpath(path, row["path"])}: {item["reason"]}')
            return
        if item['action'] == 'archive' and row['action'] == 'delete':
            row.update(action='archive', reason='submodule: ' + item['reason'])


# --- tmp --------------------------------------------------------------------

def tmp_activity(path, trees):
    """activity() of a whole tmp item, the gitdirs of linked trees in it included."""
    extra = []
    for tree in trees:
        if trees[tree] == 'linked' and inside(tree, path):
            probe = git(tree, 'rev-parse', '--absolute-git-dir', check=False)
            extra += [probe.stdout.strip()] if probe.returncode == 0 else []
    return walk(path, extra)


def mounted_inside(path):
    """A mount point at or below path: deleting through it would delete another directory's content."""
    points = (canonical(point) for _, _, point in mount_table(Path('/proc/self/mountinfo').read_text()))
    return next((point for point in points if inside(point, path)), None)


def plan_tmp(trees, needed, destinations, now):
    """tmp holds nothing long-term: an item unchanged for 14 days goes, in use or not. Git trees in it
    that can be archived are archived first; 'lost' marks what cannot."""
    rows = []
    for path in tmp_items():
        row = {'path': path, 'kind': 'tmp', 'bytes': 0}
        rows.append(row)
        if os.path.basename(path).startswith(TMP_KEEP):
            row.update(action='keep', reason='tmp: systemd removes it with its service')
            continue
        try:
            latest, row['bytes'] = tmp_activity(path, trees)
            row['modified'] = time.strftime('%Y-%m-%d', time.localtime(latest))
            if now - latest < IDLE:
                row.update(action='keep', reason='tmp: modified within 14 days')
            elif mounted_inside(path):
                row.update(action='report', reason='tmp: a file system is mounted at ' + mounted_inside(path))
            else:
                row.update(action='delete', reason='tmp: unchanged for 14 days')
                if needers(path, needed):
                    row['needers'] = needers(path, needed)
        except (OSError, subprocess.SubprocessError) as exc:
            row.update(action='keep', reason=redact(f'unreadable: {exc}'))
    rows = needers_first(rows)
    for row in rows:
        if row['action'] == 'delete':
            row['subs'] = [judge_in_tmp(tree, trees[tree], destinations)
                           for tree in innermost_first(t for t in trees if inside(t, row['path']))]
    return rows


def needers_first(rows):
    """Order tmp items so that a repository goes after the trees that need it; one that a tree which
    stays needs is reported instead."""
    due = {row['path']: row for row in rows if row['action'] == 'delete'}
    while True:
        held = [(row, tree) for row in due.values() for tree in row.get('needers', []) if tmp_item(tree) not in due]
        if not held:
            break
        for row, tree in held:
            row.update(action='report', reason='tmp: a Git tree that stays needs it: ' + tree)
            due.pop(row['path'], None)

    def depth(path, above=()):
        items = {tmp_item(tree) for tree in due[path].get('needers', [])} - {path, *above}
        return 1 + max((depth(item, (*above, path)) for item in items), default=0)
    return sorted(rows, key=lambda row: depth(row['path']) if row['path'] in due else 0)


def judge_in_tmp(tree, kind, destinations):
    item = {'path': tree, 'kind': kind, 'tmp': True}
    judge(item, destinations)
    if item['action'] not in ('delete', 'archive'):
        item['lost'] = item['reason']
    elif item.get('secrets') and item['main'] is None:
        item['secrets_lost'] = NO_MAIN_FOR_SECRETS
    return item


def tmp_report(rows):
    """What becomes of tmp, and the Git trees in it that go without an archive."""
    rows = [row for row in rows if row['kind'] == 'tmp']
    gone = [row for row in rows if row['action'] == 'delete' and row.get('result', 'removed') == 'removed']
    return {'items': len(rows), 'bytes': sum(row['bytes'] for row in rows),
            'delete_items': len(gone), 'delete_bytes': sum(row['bytes'] for row in gone),
            'top': [{k: row.get(k) for k in ('path', 'bytes', 'modified')}
                    for row in sorted(gone, key=lambda row: -row['bytes'])[:TOP]],
            'lost': [{'path': item['path'], 'reason': item[key]} for row in gone for item in parts(row)
                     for key in ('lost', 'secrets_lost') if key in item]}


def in_use(path, evidence, processes, latest, now):
    """Why the tree is in use, or None. A thread working in the tree (or in a directory inside it) counts;
    trees nested inside a thread's directory are their own items with their own evidence."""
    return (evidence['threads'].holder(path) or processes.holder(path)
            or ('modified within 14 days' if now - latest < IDLE else None))


def recheck(row, trees, evidence):
    """in_use() again right now: the same 14-day check as planning, with a fresh process scan."""
    latest, _ = activity(row['path'], row['kind'], trees)
    return in_use(row['path'], evidence, process_paths(), latest, time.time())


# --- act --------------------------------------------------------------------

def save_secrets(row, state, day):
    """Copy secret files to <main>/.local/devcloud-secrets/<day>/<dir>/ (0600), verify, return the dir.
    <dir> is the tree's directory name as it is; a second tree of that name on the same day gets a suffix.
    A .gitignore of `*` keeps the whole secrets directory out of the main workspace's Git."""
    root = os.path.join(row['main'], SECRETS_DIR)
    target = os.path.join(root, day, os.path.basename(row['path']))
    if os.path.exists(target):
        target += '-' + hashlib.sha256(row['path'].encode()).hexdigest()[:8]
    private_dirs(root, root)
    if not os.path.exists(os.path.join(root, '.gitignore')):
        Path(root, '.gitignore').write_text('*\n')
    for rel in state['secrets']:
        source, dest = os.path.join(row['path'], rel), os.path.join(target, rel)
        private_dirs(root, os.path.dirname(dest))
        data = Path(source).read_bytes()
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
        if Path(dest).read_bytes() != data:
            raise Keep('secret copy does not read back: ' + rel)
    return target


def private_dirs(root, path):
    """Make path and every directory from root down to it, each 0700 whatever the umask or an earlier run left."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    current = root
    for part in ('.', *Path(os.path.relpath(path, root)).parts):
        current = os.path.normpath(os.path.join(current, part))
        os.chmod(current, 0o700)


def secrets_saved(row, state):
    """Each secret file still has the bytes of its copy."""
    return all(Path(row['path'], rel).read_bytes() == Path(row['secrets_saved'], rel).read_bytes()
               for rel in state['secrets'])


ARCHIVE_ENV = dict(GIT_AUTHOR_NAME='devcloud-sweep', GIT_AUTHOR_EMAIL='devcloud-sweep@localhost',
                   GIT_COMMITTER_NAME='devcloud-sweep', GIT_COMMITTER_EMAIL='devcloud-sweep@localhost',
                   GIT_AUTHOR_DATE='@0 +0000', GIT_COMMITTER_DATE='@0 +0000', GIT_LITERAL_PATHSPECS='1')


def archive_env(path, state):
    """The sweep's own name, except for a remote that is not GitHub: an internal server may refuse commits
    whose committer is not the pushing account, so there it is the tree's Git identity. On GitHub that
    identity could publish a work address."""
    urls = [state['origin'], *push_urls(path)] if state['origin'] else []
    who = [git(path, 'config', key, check=False).stdout.strip() for key in ('user.name', 'user.email')]
    if not urls or not all(who) or any(github_repo(url) or local_origin(path, url) for url in urls):
        return ARCHIVE_ENV
    return dict(ARCHIVE_ENV, GIT_COMMITTER_NAME=who[0], GIT_COMMITTER_EMAIL=who[1])


def archive_commit(path, state):
    """A commit whose tree is the working tree (state['work']). Its parents keep HEAD, the index when it
    differs from HEAD (state['staged']), and a clone's other branches and stashes. Repeatable."""
    head, env = state['head'], archive_env(path, state)
    parents = [head] if head else []
    if state['staged'] != state['head_tree']:
        parents.append(git(path, 'commit-tree', state['staged'], *(('-p', head) if head else ()),
                           '-m', 'devcloud-sweep index of ' + path, env=env).stdout.strip())
    parents += [sha for sha in state['branches'] if sha != head] + state['stashes']
    if head and state['work'] == state['head_tree'] and parents == [head]:
        return head
    return git(path, 'commit-tree', state['work'], *(arg for sha in parents for arg in ('-p', sha)),
               '-m', 'devcloud-sweep archive of ' + path, env=env).stdout.strip()


def upload_findings(path, sha):
    """gitleaks findings in the commits pushing sha would upload: those on no branch or tag of origin.
    Whole histories are not scanned: a gigabyte of diff takes gitleaks tens of gigabytes of memory."""
    there = {line.split('\t')[0] for line in
             git(path, 'ls-remote', '--heads', '--tags', 'origin', timeout=120).stdout.splitlines()}
    known = git(path, 'cat-file', '--batch-check=%(objectname) %(objecttype)', input='\n'.join(there) + '\n',
                env={'GIT_NO_LAZY_FETCH': '1'}).stdout  # else a partial clone fetches them one by one
    have = [line.split()[0] for line in known.splitlines() if line.endswith((' commit', ' tag'))]
    revs = git(path, 'rev-list', '--boundary', '--stdin', input='\n'.join([sha, *('^' + tip for tip in have)]) + '\n')
    listed = revs.stdout.split()
    if all(rev.startswith('-') for rev in listed):
        return []
    # Leaving out what the boundary reaches gives the same commits, in one short argument.
    edge = [rev[1:] for rev in listed if rev.startswith('-')]
    # Merge commits (stashes, the archive commit) are read against their first parent; what another parent
    # brings is on origin or read as a commit of its own.
    return gitleaks('--source', path, '--log-opts', ' '.join(['--diff-merges=first-parent', sha, *(['--not', *edge] if edge else [])]),
                    timeout=600)  # a partial clone may wait on origin for thousands of files


ARCHIVE_REFS = 'refs/heads/devcloud-archive/*'


def branch_name(path, day, places, sha):
    """devcloud-archive/<day>/<dir> for sha, given the archive branches ({ref: sha}) of each place it goes:
    reuse a branch that holds sha wherever it exists, else a name taken nowhere."""
    taken = {}
    for refs in places:
        for ref, value in refs.items():
            taken.setdefault(ref, set()).add(value)
    same = sorted(ref for ref, values in taken.items() if values == {sha})
    if same:
        return same[0]
    # Git takes no branch name that starts or ends with a dot, holds two in a row or ends with .lock.
    base = re.sub(r'\.(?=\.|lock$|$)', '-', re.sub(r'[^A-Za-z0-9._-]+', '-', os.path.basename(path)).lstrip('.'))
    name = f'refs/heads/devcloud-archive/{day}/' + (base or 'tree')
    if name in taken:
        name += '-' + hashlib.sha256(path.encode()).hexdigest()[:8]
        if name in taken:
            raise Keep('archive branch name already used')
    return name


def remote_refs(path, url, pattern):
    lines = git(path, 'ls-remote', url, pattern, timeout=120).stdout.splitlines()
    return {ref: sha for sha, ref in (line.split('\t', 1) for line in lines)}


# Answers that will not change by trying again tomorrow. Anything else (network, timeout, server error) may.
REFUSED = re.compile(r'permission (to .* )?denied|denied to|authentication failed|returned error: 40[134]'
                     r'|could not read (username|password)|repository .*not found|remote rejected'
                     r'|does not appear to be a git repository|not our ref', re.I)
NO_MAIN_FOR_SECRETS = 'no main workspace found for its secrets'


def said(exc):
    return redact(' '.join((getattr(exc, 'stderr', '') or str(exc)).split()))[:300]


def push_urls(path):
    """Every push URL of origin, one per line: a URL may hold spaces."""
    return [url for url in git(path, 'remote', 'get-url', '--push', '--all', 'origin').stdout.split('\n') if url]


def github_repo(url):
    """(owner, name) of a GitHub URL, or None."""
    match = re.search(r'github\.com(?::\d+)?[:/]+([^/]+)/([^/]+?)(?:\.git)?/?$', url, re.I)
    return match and match.groups()


def fork_only(url):
    repo = github_repo(url)
    return bool(repo) and repo[0].lower() in FORK_ONLY


def fork_urls(path, origin):
    """The owner's fork of a GitHub origin, made when there is none ([] where that is not possible).
    GitHub answers with the existing fork; a new one takes a moment to be ready."""
    repo = github_repo(origin)
    if not repo:
        return []
    out = run(['gh', 'api', '-X', 'POST', f'repos/{repo[0]}/{repo[1]}/forks', '-F', 'default_branch_only=true'],
              check=False, timeout=120)
    if out.returncode:
        if re.search(r'HTTP 4(03|04|22)', out.stderr) and 'rate limit' not in out.stderr:
            return []
        raise Keep('forking failed, next round tries again: ' + out.stderr.strip()[:200])
    url = json.loads(out.stdout)['clone_url' if origin.startswith('http') else 'ssh_url']
    for _ in range(FORK_WAIT):
        if git(path, 'ls-remote', url, 'HEAD', check=False, timeout=120).stdout.strip():
            return [url]
        time.sleep(5)
    raise Keep('the new fork is not ready, next round tries again: ' + url)


def push(path, url, sha, ref):
    """Push without touching the tree's own refs, which would look like a change made today: newer Git
    updates the tracking refs of any remote with this URL, so its remotes are hidden from it."""
    hide = [arg for name in git(path, 'remote').stdout.split() for arg in ('-c', f'remote.{name}.url=')]
    git(path, *hide, 'push', '--no-verify', '-q', url, f'{sha}:{ref}', timeout=900)


def push_archive(path, sha, day, urls, stored, place='origin'):
    """Push sha as devcloud-archive/<day>/<dir> to every URL, skipping one that holds it already, and read
    it back from each. Each URL that holds it is appended to stored as it is confirmed, so a later failure
    still reports it. Returns the branch."""
    held = [remote_refs(path, url, ARCHIVE_REFS) for url in urls]
    name = branch_name(path, day, held, sha)
    for url, refs in zip(urls, held):
        if refs.get(name) != sha:
            push(path, url, sha, name)
        if remote_refs(path, url, name).get(name) != sha:
            raise Keep('pushed archive branch does not read back the same SHA')
        stored.append({place: redact(url), 'branch': name})
    return name


def local_archive(row, state, sha, day):
    """Store sha as devcloud-archive/<day>/<dir> in the main workspace; return (branch, where) once read back."""
    target = row['main']
    if target is None:
        raise Report('no remote takes it and it has no main workspace')
    shared = row['kind'] == 'linked' and common_dir(target) == canonical(state['common'])  # its objects are there already
    listing = git(target, 'for-each-ref', '--format=%(refname)\t%(objectname)', 'refs/heads/devcloud-archive').stdout
    existing = dict(line.split('\t') for line in listing.splitlines())
    name = branch_name(row['path'], day, [existing], sha)
    if existing.get(name) != sha:
        if shared:
            git(target, 'update-ref', name, sha, '')
        else:
            push(row['path'], target, sha, name)
    if git(target, 'rev-parse', '-q', '--verify', name + '^{commit}', check=False).stdout.strip() != sha:
        raise Keep('local archive branch does not read back the same SHA')
    return name, target


class Report(Keep):
    """Kept, and on the owner's list."""


UNREADABLE = 'Git cannot read this tree (broken .git or main repository gone)'
UNWRITABLE_INDEX = 'Git cannot read this tree: the index cannot be written (missing objects or unresolved conflicts)'


def git_failure(exc, prefix):
    said = (exc.stderr or '').strip().splitlines()
    return redact(prefix + (said[-1] if said else str(exc)))[:300]


def usable(item):
    """The tree's state right now, or Report when Git cannot work with it."""
    state = git_state(item['path'])
    if state is None:
        raise Report(UNREADABLE)
    if item['kind'] == 'linked' and not state['registered']:
        raise Report('worktree registration names another directory')
    if state['index'] is None:
        raise Report(UNWRITABLE_INDEX)
    return state


def store(item, state, day):
    """Put the archive where it can go: origin, the owner's fork, or a branch of the main workspace."""
    path, sha, stored = item['path'], item['sha'], item['stored']
    why = 'no remote'
    try:
        if state['origin'] and upload_findings(path, sha):
            why = 'gitleaks found secrets in the commits to upload'
        elif state['origin']:
            targets = push_urls(path)
            shared = next((url for url in (state['origin'], *targets) if fork_only(url)), None)
            for place, urls in (('origin', lambda path: [] if shared else targets),
                                ('fork', lambda path: fork_urls(path, shared or state['origin']))):
                try:
                    found = urls(path)
                    if found:
                        item['branch'] = push_archive(path, sha, day, found, stored, place)
                        return
                except subprocess.CalledProcessError as exc:
                    if not REFUSED.search(exc.stderr or ''):
                        raise
                    why = item['push_error'] = said(exc)
    except subprocess.SubprocessError as exc:
        why = said(exc)
        if not REFUSED.search(why):
            item['push_error'] = why
            raise Keep('push failed, next round tries again: ' + why) from exc
    item['push_error'] = why
    item['branch'], where = local_archive(item, state, sha, day)
    stored.append({'local': where, 'branch': item['branch']})


def save(item, day):
    """Save one tree (secrets, then the archive when it is not merged) and return its state, whose
    'print' remove() compares."""
    state = usable(item)
    scan_secrets(item['path'], state)
    if state['secrets'] and item['main'] is None:
        if not item.get('tmp'):
            raise Report(NO_MAIN_FOR_SECRETS)
        item['secrets_lost'] = NO_MAIN_FOR_SECRETS
    ok, why = merged(item['path'], state)
    if item.get('tmp'):
        item.update(action='delete' if ok else 'archive', reason=('merged: ' if ok else '') + why)
    elif (own(item) == 'delete') != ok:
        raise Keep('state changed after plan: ' + why)
    contents(item['path'], state)
    if own(item) == 'delete' and not state['staged'] == state['work'] == state['head_tree']:
        raise Keep('state changed after plan: content beyond HEAD')
    state['print'] = fingerprint(item['path'], state)  # what is saved below; checked again before deleting
    if state['secrets'] and item['main'] is not None:
        item['secrets_saved'] = save_secrets(item, state, day)
    if own(item) == 'archive':
        item['sha'] = archive_commit(item['path'], state)
        item['stored'] = []  # each place that holds the archive ({'origin'|'fork'|'local': where, 'branch'})
        try:
            store(item, state, day)
        except Report as exc:
            if not item.get('tmp'):
                raise
            item['lost'] = str(exc)  # tmp: nowhere to keep it, so it goes
    return state


def check_unchanged(item, saved):
    state = usable(item)
    state['secrets'] = saved['secrets']
    contents(item['path'], state)
    if fingerprint(item['path'], state) != saved['print'] or (item.get('secrets_saved') and not secrets_saved(item, saved)):
        raise Keep('changed after it was saved')
    return state


def remove(row, trees, saved, evidence):
    """Delete a saved tree (saved: [(item, state)], its own last) once nothing in it changed since it was
    saved and it is still unused right now."""
    path = row['path']
    states = [check_unchanged(item, state) for item, state in saved]
    if row['kind'] == 'tmp':
        remove_tmp(row, trees, saved, states)
        return
    reason = recheck(row, trees, evidence)  # last, right before deleting
    if reason:
        raise Keep('in use: ' + reason)
    if row['kind'] == 'linked':
        # Everything is saved by now, so --force only overrides "contains changes"; a locked tree stays.
        result = git(states[-1]['common'], 'worktree', 'remove', '--force', states[-1]['registered'], check=False)
        if result.returncode:
            raise Keep('git refused: ' + (' '.join(result.stderr.split()) or 'unknown'))
        return
    if canonical(git(path, 'rev-parse', '--show-toplevel').stdout.strip()) != path:
        raise Keep('not the top of its repository')
    git(path, 'worktree', 'prune', check=False)
    if git(path, 'worktree', 'list', '--porcelain').stdout.count('worktree ') > 1:
        raise Keep('main workspace: has linked worktrees')
    shutil.rmtree(path)


def remove_tmp(row, trees, saved, states):
    """Delete a tmp item. Its linked trees are taken off their repositories' lists first."""
    path = row['path']
    if time.time() - tmp_activity(path, trees)[0] < IDLE:
        raise Keep('tmp: modified within 14 days')
    if mounted_inside(path):
        raise Report('tmp: a file system is mounted at ' + mounted_inside(path))
    for (item, _), state in zip(saved, states):
        if item['kind'] == 'linked':
            git(state['common'], 'worktree', 'remove', '--force', state['registered'], check=False)
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.unlink(path)


def execute(rows, trees, day, log):
    """Save and delete each planned row. A /proc failure stops the round where it is (Abort): what was
    done before stays done and is in the report, the row at hand keeps what it saved, nothing after it
    is touched. A row that fails to save stays, in tmp too."""
    evidence = thread_evidence(time.time())  # read again: planning takes a while
    pending = [row for row in rows if row['action'] in ('delete', 'archive')]
    for done, row in enumerate(pending):
        try:
            if row['kind'] == 'tmp':
                if time.time() - tmp_activity(row['path'], trees)[0] < IDLE:
                    raise Keep('tmp: modified within 14 days')
                staying = [tree for tree in row.get('needers', []) if os.path.lexists(os.path.join(tree, '.git'))]
                if staying:  # it was due too, but stayed
                    raise Report('tmp: a Git tree that stays needs it: ' + staying[0])
            else:
                reason = recheck(row, trees, evidence)
                if reason:
                    raise Keep('in use: ' + reason)
            remove(row, trees, [(item, save(item, day)) for item in parts(row) if 'lost' not in item], evidence)
            row['result'] = 'removed'
        except Abort as exc:
            if any(item.get('stored') or item.get('secrets_saved') for item in parts(row)):
                row.update(result='kept', reason=f'round stopped before deleting: {exc}')  # with what it saved
                done += 1
            for rest in pending[done:]:
                rest['result'] = 'not run'
            raise
        except Report as exc:
            row.update(action='report', result='kept', reason=str(exc))
        except Keep as exc:
            row.update(result='kept', reason=str(exc))
        except subprocess.CalledProcessError as exc:
            row.update(action='report', result='kept', reason=git_failure(exc, 'Git failed: '))
        except (OSError, subprocess.SubprocessError) as exc:
            row.update(result='kept', reason=redact(f'failed: {exc}'))
        finally:
            with log.open('a') as stream:
                stream.write(json.dumps(row) + '\n')


# --- report -----------------------------------------------------------------

def category(row):
    """Report bucket: outcome, action and the rule that decided it (without per-item details)."""
    reason = row['reason']
    reason = re.sub(r'^(in use: (?:thread|process)) .*', r'\1', reason)
    if not reason.startswith(('in use: ', 'main workspace: ', 'merged: ', 'tmp: unchanged', 'tmp: modified', 'tmp: systemd')):
        reason = reason.split(':')[0]
    return ' '.join(filter(None, [row.get('result'), row['action']])) + ': ' + reason


def redact(text):
    """Drop user:token@ from any URL in text before it reaches a report."""
    return re.sub(r'(://)[^@/\s]*@', r'\1', text)


def planned(url):
    """Where a preview expects the archive of a tree with this origin."""
    return ('fork of ' if fork_only(url) else '') + destination(url)


def destination(url):
    """host/owner/repo of a remote URL, without scheme, credentials or .git."""
    url = url.strip()
    match = re.match(r'^[a-z][a-z0-9+.-]*://(?:[^@/]*@)?([^/:]+)(?::\d+)?/(.*)$', url) \
        or re.match(r'^(?:[^@/]+@)?([^/:]+):(?!/)(.*)$', url)
    if not match:
        return 'local:' + url
    return match[1].lower() + '/' + re.sub(r'\.git$', '', match[2].strip('/'))


def destinations(rows):
    """Where archives go: planned (preview), or where each one was stored (execute), also when the tree
    was kept after it was stored."""
    out = {}
    for row in rows:
        for item in parts(row):
            if item.get('stored'):
                target = ', '.join('local branch in ' + place['local'] if 'local' in place else destination(place.get('origin') or place['fork'])
                                   for place in item['stored'])
            elif own(item) == 'archive' and row['action'] in ('delete', 'archive') and row.get('result') is None:
                target = planned(item['origin']) if item.get('origin') else 'local branch in ' + item['main']
            else:
                continue
            bucket = out.setdefault(target, {'items': 0, 'bytes': 0})
            bucket['items'] += 1
            bucket['bytes'] += item.get('bytes') or 0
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
    rows = []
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
        if args.execute:
            execute(rows, trees, time.strftime('%Y%m%d'), state_dir / f'devcloud-sweep-{stamp}.jsonl')
            lap('execute')
        report.update(complete=True, items=rows)
    except Abort as exc:
        report.update(complete=False, error=str(exc), items=rows)  # what an execute did before it stopped
    report['available_after'] = available()
    report['summary'] = summarize(report['items'])
    report['tmp'] = tmp_report(report['items'])
    report['archive_destinations'] = destinations(report['items'])
    report['decide'] = sorted(({k: row.get(k) for k in ('path', 'bytes', 'reason', 'origin')}
                               for row in report['items'] if row['action'] == 'report'),
                              key=lambda r: -(r['bytes'] or 0))
    report['archived'] = [dict({k: item.get(k) for k in ('path', 'stored', 'branch', 'sha', 'push_error')},
                               result=row.get('result'))
                          for row in report['items'] for item in parts(row) if item.get('branch')]
    (state_dir / f'devcloud-sweep-{stamp}.json').write_text(json.dumps(report, indent=1))
    shown = {k: report[k] for k in report if k not in ('items', 'decide', 'archived', 'tmp')}
    shown['tmp'] = {k: v for k, v in report['tmp'].items() if k != 'lost'}
    print(json.dumps(shown, indent=1))
    return 0 if report['complete'] else 3


if __name__ == '__main__':
    sys.exit(main())
