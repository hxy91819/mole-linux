"""Unit tests for devcloud_sweep.py, one or more per rule. The end-to-end run is in
test_devcloud_sweep_acceptance.py."""
import base64
import importlib.util
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / '.claude/skills/devcloud-storage-upkeep/scripts/devcloud_sweep.py'
OLD = time.time() - 20 * 86400
GIT = ['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.com', '-c', 'init.defaultBranch=main',
       '-c', 'protocol.file.allow=always', '-c', 'commit.gpgSign=false']


@pytest.fixture
def m(tmp_path, monkeypatch):
    empty = tmp_path / 'gitconfig'
    empty.write_text('')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(empty))
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    spec = importlib.util.spec_from_file_location('devcloud_sweep_unit', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'TMP_ROOTS', [])  # pytest's own directories are in /tmp
    return module


def git(cwd, *args):
    return subprocess.run([*GIT, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def age(path):
    for parent, dirs, files in os.walk(path):
        for name in dirs + files:
            os.utime(os.path.join(parent, name), (OLD, OLD), follow_symlinks=False)
    os.utime(path, (OLD, OLD))


def repo(tmp_path, name='work', remote=True):
    tmp_path.mkdir(parents=True, exist_ok=True)
    origin = tmp_path / f'{name}-origin.git'
    work = tmp_path / name
    if remote:
        git(tmp_path, 'init', '-q', '--bare', str(origin))
        git(tmp_path, 'clone', '-q', str(origin), str(work))
    else:
        git(tmp_path, 'init', '-q', str(work))
    (work / 'a.txt').write_text('a\n')
    git(work, 'add', 'a.txt')
    git(work, 'commit', '-qm', 'a')
    if remote:
        git(work, 'push', '-q', 'origin', 'main')
    return work, origin


def stash(work):
    """A stash entry made with plumbing (this host's git wrapper blocks `git stash push`)."""
    sha = git(work, 'commit-tree', 'HEAD^{tree}', '-p', 'HEAD', '-p', 'HEAD', '-m', 'WIP on main')
    git(work, 'update-ref', '--create-reflog', '-m', 'WIP on main', 'refs/stash', sha)
    return sha


def token():
    """A GitHub token gitleaks reports, built at run time so this file holds no literal token."""
    return 'ghp_' + 'Ab1Cd2Ef3Gh4' * 3


def private_key():
    return ('-----BEGIN RSA ' + 'PRIVATE KEY-----\n' + base64.b64encode(bytes(range(96))).decode()
            + '\n-----END RSA ' + 'PRIVATE KEY-----\n')


def evidence(m, threads=None):
    threads = {m.canonical(p): r for p, r in (threads or {}).items()}
    return {'threads': m.Paths(threads, threads), 'status': 'complete'}


def idle(m, path, ev=None, processes=None):
    return m.in_use(m.canonical(str(path)), ev or evidence(m), processes or m.Paths([]), OLD, time.time())


def state_of(m, path):
    """git_state() plus the secret scan and content trees, as decide() and execute() see it."""
    path = m.canonical(str(path))
    state = m.git_state(path)
    m.scan_secrets(path, state)
    m.contents(path, state)
    return state


# --- in use: threads active within 14 days (auxiliary) ----------------------

def fake_bb(m, monkeypatch, threads, page=2):
    monkeypatch.setattr(m, 'bb_command', lambda: ['bb'])
    monkeypatch.setattr(m, 'BB_PAGE', page)
    calls = []

    def bb_json(_bb, *args):
        calls.append(args)
        assert args[:2] == ('thread', 'list')  # threads are all the sweep asks BB for
        offset, limit = int(args[args.index('--offset') + 1]), int(args[args.index('--limit') + 1])
        return threads[offset:offset + limit]
    monkeypatch.setattr(m, 'bb_json', bb_json)
    return calls


def thread(i, path=None, days=1, **extra):
    at = (time.time() - days * 86400) * 1000
    return {'id': f'thr_{i}', 'environmentPath': str(path) if path else None, 'updatedAt': at, 'createdAt': at,
            **extra}


def test_a_thread_counts_by_its_directory_and_last_activity_only(m, monkeypatch, tmp_path):
    threads = [thread('new', tmp_path / 'new', days=13), thread('old', tmp_path / 'old', days=15),
               thread('run', tmp_path / 'run', days=40, status='active', queuedWork='queued'),
               thread('arch', tmp_path / 'arch', days=1, archivedAt=1)]
    calls = fake_bb(m, monkeypatch, threads)
    ev = m.thread_evidence(time.time())
    assert ev['status'] == 'complete'
    assert idle(m, tmp_path / 'new', ev).startswith('thread thr_new (last activity ')
    assert idle(m, tmp_path / 'arch', ev).startswith('thread thr_arch')  # archived, yet active 1 day ago
    assert idle(m, tmp_path / 'old', ev) is None
    assert idle(m, tmp_path / 'run', ev) is None  # run status is not looked at, only the last activity
    assert all('--include-archived' in c for c in calls if c[0] == 'thread')


def test_trees_nested_in_an_active_thread_directory_are_judged_on_their_own(m, tmp_path):
    ev = evidence(m, {str(tmp_path / 'checkout'): 'thread thr_a (last activity 2026-12-21)'})
    assert idle(m, tmp_path / 'checkout', ev).startswith('thread thr_a')
    assert idle(m, tmp_path, ev).startswith('thread thr_a')  # deleting it would delete the thread's directory
    assert idle(m, tmp_path / 'checkout' / '.worktrees' / 'feature', ev) is None


def test_threads_are_read_across_pages(m, monkeypatch, tmp_path):
    threads = [thread(i, tmp_path / str(i)) for i in range(5)]
    fake_bb(m, monkeypatch, threads)
    ev = m.thread_evidence(time.time())
    assert all(idle(m, tmp_path / str(i), ev) for i in range(5))


def test_missing_or_broken_bb_never_stops_the_round(m, monkeypatch):
    def broken(*_args):
        raise OSError('bb: connection refused')
    monkeypatch.setattr(m, 'bb_command', lambda: ['bb'])
    monkeypatch.setattr(m, 'bb_json', broken)
    ev = m.thread_evidence(time.time())
    assert ev['status'].startswith('partial') and not ev['threads'].items


def test_threads_already_read_count_when_a_later_bb_query_fails(m, monkeypatch, tmp_path):
    threads = [thread(i, tmp_path / str(i)) for i in range(3)]
    fake_bb(m, monkeypatch, threads)
    good = m.bb_json

    def failing(bb, *args):
        if int(args[args.index('--offset') + 1]) >= 2:
            raise OSError('bb: timed out')
        return good(bb, *args)
    monkeypatch.setattr(m, 'bb_json', failing)
    ev = m.thread_evidence(time.time())
    assert ev['status'].startswith('partial: thread list: bb: timed out')
    assert idle(m, tmp_path / '0', ev) and idle(m, tmp_path / '1', ev)  # the first page still counts
    assert idle(m, tmp_path / '2', ev) is None


def test_host_without_bb_is_judged_on_files_and_processes_only(m, monkeypatch):
    monkeypatch.delenv('BB_CLI', raising=False)
    ev = m.thread_evidence(time.time())
    assert ev['status'] == 'unavailable: BB_CLI is not set' and not ev['threads'].items


def test_launcher_starts_the_sweep_without_bb(tmp_path):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    (bin_dir / 'systemctl').write_text('#!/bin/sh\nexit 3\n')  # no sweep running
    (bin_dir / 'systemd-run').write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {tmp_path}/args\n')
    for tool in ('systemctl', 'systemd-run'):
        (bin_dir / tool).chmod(0o755)
    env = {'PATH': f'{bin_dir}:/usr/bin:/bin', 'HOME': str(tmp_path), 'BB_CLI': str(tmp_path / 'no-bb')}
    out = subprocess.run(['bash', str(SCRIPT.with_name('devcloud_sweep_run.sh')), '--execute'],
                         env=env, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    args = (tmp_path / 'args').read_text().splitlines()
    assert args[-1] == '--execute' and not any(a.startswith('--setenv=BB_CLI') for a in args)


# --- in use: processes ------------------------------------------------------

def test_process_cwd_and_open_file_keep_the_tree(m, tmp_path):
    (tmp_path / 'cwd').mkdir()
    (tmp_path / 'open').mkdir()
    (tmp_path / 'open' / 'f').write_text('x')
    sleeper = subprocess.Popen(['sleep', '60'], cwd=tmp_path / 'cwd')
    reader = subprocess.Popen([sys.executable, '-c', 'import sys,time; f=open(sys.argv[1]); print(1, flush=True); time.sleep(60)',
                               str(tmp_path / 'open' / 'f')], stdout=subprocess.PIPE, cwd='/')
    try:
        reader.stdout.readline()
        found = m.process_paths()
        assert found.holder(m.canonical(str(tmp_path / 'cwd'))) == f'process {sleeper.pid}'
        assert found.holder(m.canonical(str(tmp_path / 'open'))) == f'process {reader.pid}'
        assert found.holder(m.canonical(str(tmp_path / 'idle'))) is None
    finally:
        for p in (sleeper, reader):
            p.kill()
            p.wait()


def test_proc_read_failure_aborts(m, monkeypatch):
    def denied(path):
        raise PermissionError(13, 'Permission denied', path)
    monkeypatch.setattr(m.os, 'readlink', denied)
    with pytest.raises(m.Abort, match='/proc scan failed'):
        m.process_paths()


HOST_MOUNTS = """22 1 253:1 / / rw shared:1 - ext4 /dev/vda1 rw
30 22 253:16 / /data rw shared:2 - ext4 /dev/vdb rw
31 22 253:16 /system-tmp /tmp rw shared:3 - ext4 /dev/vdb rw
"""
CONTAINER_MOUNTS = """500 400 0:77 / / rw - overlay overlay rw
501 500 253:16 /code/app/samples /workspace/samples rw - ext4 /dev/vdb rw
502 500 253:16 /system-tmp/run\\040dir /run-dir rw - ext4 /dev/vdb rw
503 500 0:80 / /proc rw - proc proc rw
"""


def test_container_paths_are_seen_as_the_host_paths_they_mount(m):
    view = m.host_view(m.mount_table(HOST_MOUNTS), m.mount_table(CONTAINER_MOUNTS))
    assert view == [('/workspace/samples', '/data/code/app/samples'), ('/run-dir', '/data/system-tmp/run dir')]
    assert m.translate(view, '/workspace/samples/a/b') == '/data/code/app/samples/a/b'
    assert m.translate(view, '/run-dir') == '/data/system-tmp/run dir'
    assert m.translate(view, '/app/main.py') is None  # the container's own overlay root


def test_of_mounts_stacked_on_one_point_only_the_top_one_counts(m):
    """A container's /tmp under systemd PrivateTmp: a second mount on /tmp hides the first."""
    stacked = CONTAINER_MOUNTS + '504 500 253:16 /system-tmp /tmp rw - ext4 /dev/vdb rw\n' \
        + '505 504 253:16 /system-tmp/systemd-private-x/tmp//deleted /tmp rw - ext4 /dev/vdb rw\n'
    view = m.host_view(m.mount_table(HOST_MOUNTS), m.mount_table(stacked))
    assert m.translate(view, '/tmp/project') == '/data/system-tmp/systemd-private-x/tmp/deleted/project'
    seen = m.host_view(m.mount_table(HOST_MOUNTS), m.mount_table(stacked), lambda point, path: point != '/tmp')
    assert m.translate(seen, '/tmp/project') is None and m.translate(seen, '/run-dir') == '/data/system-tmp/run dir'


def test_a_process_in_another_mount_namespace_keeps_the_tree_it_mounts(m, tmp_path):
    tree = tmp_path / 'tree'
    tree.mkdir()
    point = tmp_path / 'point'
    point.mkdir()
    script = f'mount --bind {tree} {point} && cd {point} && echo ready && exec sleep 60'
    for unshare in (['unshare', '--mount', '--propagation', 'private'], ['unshare', '-rm', '--propagation', 'private']):
        proc = subprocess.Popen([*unshare, 'sh', '-c', script], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        if proc.stdout.readline().strip() == 'ready':
            break
        proc.wait()
    else:
        pytest.skip('no mount namespace available here')
    try:
        found = m.process_paths()
        assert found.holder(m.canonical(str(tree))).startswith(f'process {proc.pid}')
    finally:
        proc.kill()
        proc.wait()


# --- in use: any change within 14 days --------------------------------------

def test_any_change_within_14_days_keeps_the_tree(m, tmp_path):
    work, _ = repo(tmp_path)
    (work / 'deep' / 'er').mkdir(parents=True)
    (work / 'deep' / 'er' / 'f').write_text('x')
    age(work)
    latest, size = m.activity(str(work), 'clone', {})
    assert time.time() - latest > m.IDLE and size > 0
    assert m.in_use(m.canonical(str(work)), evidence(m), m.Paths([]), latest, time.time()) is None
    thirteen = time.time() - 13 * 86400
    os.utime(work / 'deep' / 'er' / 'f', (thirteen, thirteen))
    latest, _ = m.activity(str(work), 'clone', {})
    assert m.in_use(m.canonical(str(work)), evidence(m), m.Paths([]), latest, time.time()) == 'modified within 14 days'


def test_fetched_objects_and_nested_trees_are_not_activity(m, tmp_path):
    work, _ = repo(tmp_path)
    inner, _ = repo(work, 'inner', remote=False)
    age(work)
    (work / '.git' / 'objects' / 'new').write_text('pack')
    (inner / 'a.txt').write_text('changed')
    latest, _ = m.activity(str(work), 'clone', {str(work): 'clone', str(inner): 'clone'})
    assert time.time() - latest > m.IDLE


def test_linked_tree_counts_its_gitdir(m, tmp_path):
    work, _ = repo(tmp_path)
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '-b', 'side', str(linked))
    age(tmp_path)
    git(linked, 'commit', '-q', '--allow-empty', '-m', 'only metadata changes')
    latest, _ = m.activity(str(linked), 'linked', {})
    assert time.time() - latest < m.IDLE


def test_linked_tree_counts_the_gitdir_directory_itself(m, tmp_path):
    """mono2/.worktrees/hermes-0225-adapted: only its gitdir's own mtime was recent."""
    work, _ = repo(tmp_path)
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '-b', 'side', str(linked))
    age(tmp_path)
    gitdir = work / '.git' / 'worktrees' / 'linked'
    nine = time.time() - 9 * 86400
    os.utime(gitdir, (nine, nine))
    latest, _ = m.activity(m.canonical(str(linked)), 'linked', {})
    assert time.time() - latest < m.IDLE


# --- main workspaces --------------------------------------------------------

def test_main_workspaces_are_top_level_code_repos_and_repos_with_worktrees(m, tmp_path, monkeypatch):
    code = tmp_path / 'code'
    top, _ = repo(code, 'top')
    source, _ = repo(tmp_path / 'proj', 'src')
    holder, _ = repo(tmp_path / 'deep', 'holder')
    git(holder, 'worktree', 'add', '-q', '--detach', str(tmp_path / 'linked'))
    plain, _ = repo(tmp_path / 'deep', 'plain')
    monkeypatch.setattr(m, 'CODE_ROOT', m.canonical(str(code)))
    c = lambda p: m.canonical(str(p))
    trees = {c(top): 'clone', c(source): 'clone', c(holder): 'clone', c(plain): 'clone',
             c(tmp_path / 'linked'): 'linked'}
    expected = {c(top): 'top-level repository of ' + c(code), c(holder): 'has linked worktrees'}
    assert m.main_workspaces(trees) == expected
    monkeypatch.setattr(m, 'TMP_ROOTS', [str(tmp_path / 'deep')])  # nothing is kept in tmp
    assert m.main_workspaces(trees) == {c(top): expected[c(top)]}


def destinations(m, *mains):
    return m.Destinations({m.canonical(str(p)): 'main' for p in mains})


def test_main_workspace_of_a_clone_is_found_by_origin_local_path_or_root_commit(m, tmp_path):
    main, origin = repo(tmp_path / 'code', 'main')
    same = tmp_path / 'same'
    git(tmp_path, 'clone', '-q', str(origin), str(same))
    from_main = tmp_path / 'from-main'
    git(tmp_path, 'clone', '-q', str(main), str(from_main))
    detached = tmp_path / 'detached'
    git(tmp_path, 'clone', '-q', str(origin), str(detached))
    git(detached, 'remote', 'remove', 'origin')
    stranger = tmp_path / 'stranger'
    git(tmp_path, 'init', '-q', str(stranger))
    (stranger / 'other.txt').write_text('unrelated history\n')
    git(stranger, 'add', 'other.txt')
    git(stranger, 'commit', '-qm', 'unrelated')
    d = destinations(m, main)
    c = lambda p: m.canonical(str(p))
    for tree in (same, from_main, detached):
        assert d.find(c(tree), m.git_state(c(tree))) == c(main), tree
    assert d.find(c(stranger), m.git_state(c(stranger))) is None
    assert d.find(c(main), m.git_state(c(main))) is None  # a main workspace is never its own destination


def test_a_clone_of_a_linked_worktree_belongs_to_that_worktree_s_repository(m, tmp_path, monkeypatch):
    """mono2 fixtures cloned from a mono2 worktree went to another project sharing a root commit."""
    mono, origin = repo(tmp_path / 'deep', 'mono')
    linked = tmp_path / 'deep' / 'env'
    git(mono, 'worktree', 'add', '-q', '-b', 'env', str(linked))
    other = tmp_path / 'code' / 'other'
    git(tmp_path, 'clone', '-q', str(origin), str(other))  # shares the root commit, ranks first
    fixture = tmp_path / 'fixture'
    git(tmp_path, 'clone', '-q', str(linked), str(fixture))
    monkeypatch.setattr(m, 'CODE_ROOT', m.canonical(str(tmp_path / 'code')))
    c = lambda p: m.canonical(str(p))
    assert destinations(m, mono, other).find(c(fixture), m.git_state(c(fixture))) == c(mono)
    git(fixture, 'remote', 'set-url', 'origin', '../deep/env')  # a relative path names the same tree
    assert destinations(m, mono, other).find(c(fixture), m.git_state(c(fixture))) == c(mono)


def test_a_merged_in_history_is_not_the_same_first_commit(m, tmp_path):
    """Root commits must be the same set: a project that merged a library's history is not its clone."""
    library, _ = repo(tmp_path / 'code', 'library', remote=False)
    app = tmp_path / 'app'
    git(tmp_path, 'init', '-q', str(app))
    (app / 'app.txt').write_text('app\n')
    git(app, 'add', 'app.txt')
    git(app, 'commit', '-qm', 'app')
    git(app, 'pull', '-q', '--no-rebase', '--allow-unrelated-histories', str(library), 'main')
    copy = tmp_path / 'copy'
    git(tmp_path, 'clone', '-q', str(library), str(copy))
    git(copy, 'remote', 'remove', 'origin')
    c = lambda p: m.canonical(str(p))
    d = destinations(m, library)
    assert d.find(c(app), m.git_state(c(app))) is None
    assert d.find(c(copy), m.git_state(c(copy))) == c(library)


# --- idle Git trees ---------------------------------------------------------

def decide(m, path, *mains):
    path = m.canonical(str(path))
    row = {'path': path, 'kind': 'linked' if os.path.isfile(os.path.join(path, '.git')) else 'clone'}
    result = m.decide(row, m.git_state(path), destinations(m, *mains))
    return result, row


def with_main(tmp_path):
    """An idle clone and a main workspace cloned from the same origin."""
    main, origin = repo(tmp_path / 'code', 'main')
    work = tmp_path / 'work'
    git(tmp_path, 'clone', '-q', str(origin), str(work))
    return work, origin, main


def test_merged_when_clean_and_in_origin_default_branch(m, tmp_path):
    work, _, main = with_main(tmp_path)
    (result, row) = decide(m, work, main)
    assert result == ('delete', 'merged: in origin default branch') and row['main'] == m.canonical(str(main))


def test_merged_when_commits_reach_origin_default_through_other_pushes(m, tmp_path):
    work, origin, main = with_main(tmp_path)
    git(work, 'commit', '-q', '--allow-empty', '-m', 'local')
    other = tmp_path / 'other'
    git(tmp_path, 'clone', '-q', str(origin), str(other))
    git(other, 'pull', '-q', '--ff-only', str(work), 'main')
    git(other, 'push', '-q', 'origin', 'main')
    assert decide(m, work, main)[0] == ('delete', 'merged: in origin default branch')


def test_commits_only_on_another_origin_branch_are_archived(m, tmp_path):
    work, _, main = with_main(tmp_path)
    git(work, 'commit', '-q', '--allow-empty', '-m', 'feature')
    git(work, 'push', '-q', 'origin', 'HEAD:refs/heads/feature')
    assert decide(m, work, main)[0] == ('archive', 'commits not in origin default branch')


def test_an_origin_head_that_names_no_branch_is_no_default_branch(m, tmp_path):
    work, origin, main = with_main(tmp_path)
    git(origin, 'update-ref', '--no-deref', 'HEAD', git(origin, 'rev-parse', 'main'))
    assert 'ref: ' not in git(work, 'ls-remote', '--symref', 'origin', 'HEAD')
    assert decide(m, work, main)[0] == ('archive', 'origin default branch unknown')


def test_stale_tracking_refs_of_a_vanished_origin_are_not_proof(m, tmp_path):
    """bj8-takeover-master-baseline: origin was gone, its tracking refs still held HEAD."""
    work, origin, main = with_main(tmp_path)
    shutil.rmtree(origin)
    assert git(work, 'branch', '-r', '--contains', 'HEAD')
    assert decide(m, work, main)[0] == ('archive', 'origin unreachable')


def test_local_merge_commits_are_archived_even_if_their_parents_are_upstream(m, tmp_path):
    work, origin, main = with_main(tmp_path)
    other = tmp_path / 'other'
    git(tmp_path, 'clone', '-q', str(origin), str(other))
    (other / 'b.txt').write_text('b\n')
    git(other, 'add', 'b.txt')
    git(other, 'commit', '-qm', 'b upstream')
    git(other, 'push', '-q', 'origin', 'main')
    git(work, 'checkout', '-q', '-b', 'side')
    (work / 'b.txt').write_text('b\n')
    git(work, 'add', 'b.txt')
    git(work, 'commit', '-qm', 'b locally')
    git(work, 'checkout', '-q', 'main')
    git(work, 'merge', '-q', '--no-ff', '-m', 'merge side', 'side')
    assert decide(m, work, main)[0] == ('archive', 'commits not in origin default branch')


def test_patch_equivalent_commits_are_not_in_the_default_branch(m, tmp_path):
    """Only commits the default branch contains count (owner, decision 1); a rebased copy is archived."""
    work, origin, main = with_main(tmp_path)
    other = tmp_path / 'other'
    git(tmp_path, 'clone', '-q', str(origin), str(other))
    for tree, message in ((work, 'mine'), (other, 'theirs')):
        (tree / 'a.txt').write_text('a\nb\n')
        git(tree, 'commit', '-qam', message)
    git(other, 'push', '-q', 'origin', 'main')
    assert decide(m, work, main)[0] == ('archive', 'commits not in origin default branch')


@pytest.mark.parametrize('change, reason', [
    (lambda w: (w / 'a.txt').write_text('edit'), 'uncommitted changes'),
    (lambda w: (w / 'new.txt').write_text('new'), 'uncommitted changes'),
    (stash, 'uncommitted changes'),
    (lambda w: (w / 'staged.txt').write_text('s') and git(w, 'add', 'staged.txt'), 'uncommitted changes'),
    (lambda w: git(w, 'commit', '-q', '--allow-empty', '-m', 'local'), 'commits not in origin default branch'),
    (lambda w: git(w, 'branch', 'feature', git(w, 'commit-tree', 'HEAD^{tree}', '-p', 'HEAD', '-m', 'x')),
     'commits not in origin default branch'),
    (lambda w: (git(w, 'update-index', '--skip-worktree', 'a.txt'), (w / 'a.txt').write_text('hidden edit')),
     'uncommitted changes'),
])
def test_unmerged_trees_are_archived(m, tmp_path, change, reason):
    work, _, main = with_main(tmp_path)
    change(work)
    assert decide(m, work, main)[0] == ('archive', reason)


def test_a_sparse_checkout_is_no_deletion_yet_its_files_outside_the_cone_are_kept(m, tmp_path):
    """sru-sh-night32/mono2: 44,228 skip-worktree entries, clean for Git."""
    work, _, main = with_main(tmp_path)
    for name in ('inside', 'outside'):
        (work / name).mkdir()
        (work / name / 'f.txt').write_text(name)
    git(work, 'add', '-A')
    git(work, 'commit', '-qm', 'two dirs')
    git(work, 'push', '-q', 'origin', 'main')
    git(work, 'sparse-checkout', 'set', 'inside')
    assert not (work / 'outside').exists() and git(work, 'status', '--porcelain') == ''
    assert decide(m, work, main)[0] == ('delete', 'merged: in origin default branch')
    (work / 'outside').mkdir()
    (work / 'outside' / 'new.txt').write_text('written outside the cone')
    assert decide(m, work, main)[0] == ('archive', 'uncommitted changes')
    state = state_of(m, work)
    archived = git(work, 'ls-tree', '-r', '--name-only', state['work']).split()
    assert {'outside/f.txt', 'outside/new.txt', 'inside/f.txt', 'a.txt'} <= set(archived)


def test_no_origin_with_a_main_workspace_is_archived_locally(m, tmp_path):
    work, _, main = with_main(tmp_path)
    git(work, 'remote', 'remove', 'origin')
    git(work, 'commit', '-q', '--allow-empty', '-m', 'local only')
    assert decide(m, work, main)[0] == ('archive', 'no origin')


def test_a_bundle_file_as_origin_counts_as_no_origin(m, tmp_path):
    source, _ = repo(tmp_path / 'code', 'main')
    bundle = tmp_path / 'snapshots.bundle'
    git(source, 'bundle', 'create', '-q', str(bundle), '--all')
    clone = tmp_path / 'replay'
    git(tmp_path, 'clone', '-q', '-b', 'main', str(bundle), str(clone))
    assert decide(m, clone, source)[0] == ('archive', 'no origin')


def test_a_clone_as_origin_is_asked_for_its_own_head(m, tmp_path):
    """Such an origin also lists refs/remotes/origin/HEAD, which is not its default branch."""
    _, _, main = with_main(tmp_path)
    git(main, 'remote', 'set-head', 'origin', 'main')
    clone = tmp_path / 'from-main'
    git(tmp_path, 'clone', '-q', str(main), str(clone))
    assert decide(m, clone, main)[0] == ('delete', 'merged: in origin default branch')


def test_a_main_workspace_is_only_needed_without_a_remote_or_for_secrets(m, tmp_path):
    work, _ = repo(tmp_path, 'lonely', remote=False)
    assert decide(m, work)[0] == ('report', 'no remote and no main workspace')
    clone, _ = repo(tmp_path, 'clone')
    assert decide(m, clone)[0] == ('delete', 'merged: in origin default branch')
    (clone / 'wip.txt').write_text('wip')
    assert decide(m, clone)[0] == ('archive', 'uncommitted changes')
    (clone / '.env').write_text('GITHUB_TOKEN=' + token() + '\n')
    assert decide(m, clone)[0] == ('report', 'no main workspace found for its secrets')



def test_linked_tree_whose_registration_names_another_directory_is_reported(m, tmp_path):
    """release-train-r2-source: its gitdir's back-link named a different directory."""
    work, _ = repo(tmp_path)
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '--detach', str(linked))
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    (work / '.git' / 'worktrees' / 'linked' / 'gitdir').write_text(str(elsewhere / '.git') + '\n')
    assert decide(m, linked)[0] == ('report', 'worktree registration names another directory')


def test_unreadable_git_tree_is_reported(m, tmp_path):
    broken = tmp_path / 'broken'
    broken.mkdir()
    (broken / '.git').write_text('gitdir: /nonexistent/worktrees/x\n')
    assert decide(m, broken)[0] == ('report', 'Git cannot read this tree (broken .git or main repository gone)')


def test_a_tree_whose_git_objects_are_gone_is_reported(m, tmp_path, monkeypatch):
    """oc-core-followup-public: tmp aging had deleted its pack files; only the working files are left."""
    work, _, main = with_main(tmp_path)
    (work / 'wip.txt').write_text('only copy\n')
    git(work, 'add', 'wip.txt')
    git(work, 'gc', '-q')
    for pack in (work / '.git' / 'objects' / 'pack').glob('*.pack'):
        pack.unlink()
    age(tmp_path)
    monkeypatch.setattr(m, 'CODE_ROOT', m.canonical(str(tmp_path / 'code')))
    c = lambda p: m.canonical(str(p))
    rows = {r['path']: r for r in m.plan({c(work): 'clone', c(main): 'clone'}, evidence(m), m.Paths([]), time.time())}
    assert rows[c(work)]['action'] == 'report' and rows[c(work)]['reason'].startswith('Git cannot read this tree')
    assert (work / 'wip.txt').exists()


def test_a_repository_stays_while_a_linked_tree_on_disk_uses_it(m, tmp_path):
    """test_a_registration_that_chang0: Git lists the tree as prunable (its record names another
    directory), yet the tree's .git still leads into this repository."""
    work, _ = repo(tmp_path)
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '--detach', str(linked))
    (linked / 'dirty.txt').write_text('x')
    (work / '.git' / 'worktrees' / 'linked' / 'gitdir').write_text(str(tmp_path / 'elsewhere' / '.git') + '\n')
    assert 'prunable' in git(work, 'worktree', 'list', '--porcelain')
    age(tmp_path)
    c = lambda p: m.canonical(str(p))
    rows = {r['path']: r for r in m.plan({c(work): 'clone', c(linked): 'linked'}, evidence(m), m.Paths([]), time.time())}
    assert rows[c(linked)]['action'] == 'report'
    assert rows[c(work)]['reason'] == 'main workspace: has linked worktrees'


def test_a_repository_whose_objects_another_tree_borrows_stays(m, tmp_path):
    """ops-archguard-mr: operations-scanners has no objects of its own (alternates)."""
    lender, _ = repo(tmp_path, 'lender')
    borrower = tmp_path / 'borrower'
    git(tmp_path, 'clone', '-q', '--shared', str(lender), str(borrower))
    age(tmp_path)
    c = lambda p: m.canonical(str(p))
    rows = {r['path']: r for r in m.plan({c(lender): 'clone', c(borrower): 'clone'}, evidence(m), m.Paths([]), time.time())}
    assert rows[c(lender)]['action'] == 'report'
    assert rows[c(lender)]['reason'] == 'another Git tree uses its objects: ' + c(borrower)
    assert not rows[c(borrower)]['reason'].startswith('another Git tree')


def test_linked_worktree_main_is_its_main_repository(m, tmp_path):
    work, _ = repo(tmp_path)
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '-b', 'side', str(linked))
    (linked / 'x.txt').write_text('dirty')
    (result, row) = decide(m, linked)
    assert result == ('archive', 'uncommitted changes') and row['main'] == m.canonical(str(work))


# --- secrets (gitleaks) ---------------------------------------------------

def test_secrets_are_files_gitleaks_reports_outside_git_history(m, tmp_path):
    work, _, main = with_main(tmp_path)
    (work / 'committed.env').write_text('GITHUB_TOKEN=' + token() + '\n')
    (work / 'rotated.pem').write_text('placeholder\n')
    (work / '.gitignore').write_text('config/\n')
    git(work, 'add', '-A')
    git(work, 'commit', '-qm', 'files')
    (work / 'rotated.pem').write_text(private_key())              # modified tracked file
    (work / 'config' / 'deep').mkdir(parents=True)
    (work / 'config' / 'deep' / 'app.yml').write_text('token: ' + token() + '\n')  # inside an ignored dir
    (work / 'id_ed25519_sk').write_text(private_key())            # untracked, any name
    (work / '.env.example').write_text('GITHUB_TOKEN=' + token() + '\n')  # template
    (work / 'notes.txt').write_text('no secret here\n')
    state = state_of(m, work)
    assert state['secrets'] == ['config/deep/app.yml', 'id_ed25519_sk', 'rotated.pem']  # committed.env is history
    archived = git(work, 'ls-tree', '-r', '--name-only', state['work']).split()
    assert {'.env.example', 'notes.txt', 'rotated.pem'} <= set(archived)
    assert 'id_ed25519_sk' not in archived and git(work, 'show', state['work'] + ':rotated.pem') == 'placeholder'


def test_a_secret_hidden_from_git_status_is_still_a_secret(m, tmp_path):
    work, _ = repo(tmp_path)
    (work / 'config.env').write_text('PLAIN=1\n')
    git(work, 'add', 'config.env')
    git(work, 'commit', '-qm', 'config')
    git(work, 'update-index', '--assume-unchanged', 'config.env')
    (work / 'config.env').write_text('GITHUB_TOKEN=' + token() + '\n')
    assert git(work, 'status', '--porcelain') == ''
    state = state_of(m, work)
    assert state['secrets'] == ['config.env']
    assert git(work, 'show', m.archive_commit(str(work), state) + ':config.env') == 'PLAIN=1'


@pytest.mark.parametrize('report', ['', '{}', 'null', '[{"Line": 1}]'])
def test_an_unreadable_gitleaks_report_is_an_error_not_a_clean_tree(m, tmp_path, monkeypatch, report):
    real = m.run

    def run(args, **kwargs):
        result = real(['true'], **kwargs) if args[0] == 'gitleaks' else real(args, **kwargs)
        if args[0] == 'gitleaks':
            Path(args[args.index('--report-path') + 1]).write_text(report)
        return result
    monkeypatch.setattr(m, 'run', run)
    with pytest.raises(subprocess.SubprocessError, match='gitleaks'):
        m.gitleaks('--no-git', '--source', str(tmp_path))


def test_a_failed_gitleaks_scan_is_an_error_not_a_clean_tree(m, tmp_path):
    with pytest.raises(subprocess.SubprocessError, match='gitleaks failed'):
        m.gitleaks('--source', str(tmp_path), '--log-opts', 'no-such-revision')


def test_only_secrets_left_counts_as_merged(m, tmp_path):
    work, _, main = with_main(tmp_path)
    (work / '.env').write_text('GITHUB_TOKEN=' + token() + '\n')
    (result, row) = decide(m, work, main)
    assert result == ('delete', 'merged: in origin default branch') and row['secrets'] == 1


def test_save_secrets_copies_with_0600_and_keeps_its_directory_out_of_git(m, tmp_path):
    work, _, main = with_main(tmp_path)
    (work / 'sub').mkdir()
    (work / 'sub' / '.env').write_text('GITHUB_TOKEN=' + token() + '\n')
    state = state_of(m, work)
    row = {'path': m.canonical(str(work)), 'main': m.canonical(str(main))}
    target = m.save_secrets(row, state, '20261222')
    assert target == m.canonical(str(main / '.local' / 'devcloud-secrets' / '20261222' / 'work'))
    saved = Path(target) / 'sub' / '.env'
    assert saved.read_text().startswith('GITHUB_TOKEN=') and stat.S_IMODE(saved.stat().st_mode) == 0o600
    secrets = main / '.local' / 'devcloud-secrets'
    for folder in (secrets, secrets / '20261222', Path(target), Path(target) / 'sub'):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700, folder
    assert (work / 'sub' / '.env').exists()  # copied; the tree itself is removed later
    assert git(main, 'status', '--porcelain', '--untracked-files=all') == ''
    assert not (main / '.git' / 'info' / 'exclude').exists() or '.local' not in (main / '.git' / 'info' / 'exclude').read_text()
    assert m.save_secrets(row, state, '20261222').startswith(target + '-')  # a second copy never overwrites


def test_archive_commit_holds_everything_but_secrets_and_is_repeatable(m, tmp_path):
    work, _ = repo(tmp_path)
    (work / 'tracked.env').write_text('placeholder\n')
    git(work, 'add', '-A')
    git(work, 'commit', '-qm', 'env')
    stashed = stash(work)
    (work / 'a.txt').write_text('edited\n')
    (work / 'untracked.txt').write_text('u\n')
    (work / 'tracked.env').write_text('GITHUB_TOKEN=' + token() + '\n')
    (work / 'new.pem').write_text(private_key())
    state = state_of(m, work)
    first, second = m.archive_commit(str(work), state), m.archive_commit(str(work), state)
    assert first == second
    assert git(work, 'show', first + ':a.txt') == 'edited'
    assert git(work, 'show', first + ':untracked.txt') == 'u'
    assert git(work, 'show', first + ':tracked.env') == 'placeholder'  # the committed version, not the secret
    assert 'new.pem' not in git(work, 'ls-tree', '--name-only', first)
    assert state['stashes'] == [stashed] and git(work, 'rev-parse', first + '^2') == stashed
    assert git(work, 'status', '--porcelain') == 'M a.txt\n M tracked.env\n?? new.pem\n?? untracked.txt'


def test_archive_keeps_content_that_exists_only_in_the_index(m, tmp_path):
    """oc-legacy-profile-fix-20261024: no commits, files staged and then deleted from disk."""
    work = tmp_path / 'staged-only'
    git(tmp_path, 'init', '-q', str(work))
    (work / 'kept.txt').write_text('only in the index\n')
    git(work, 'add', 'kept.txt')
    (work / 'kept.txt').unlink()
    state = state_of(m, work)
    assert state['head'] is None and state['staged'] != state['head_tree']
    sha = m.archive_commit(str(work), state)
    assert git(work, 'show', sha + '^1:kept.txt') == 'only in the index'
    assert 'kept.txt' not in git(work, 'ls-tree', '--name-only', sha)  # the working tree, as it is


def test_staged_version_differing_from_the_file_is_kept_too(m, tmp_path):
    work, _ = repo(tmp_path)
    (work / 'a.txt').write_text('staged\n')
    git(work, 'add', 'a.txt')
    (work / 'a.txt').write_text('on disk\n')
    sha = m.archive_commit(str(work), state_of(m, work))
    assert git(work, 'show', sha + ':a.txt') == 'on disk'
    assert git(work, 'show', sha + '^2:a.txt') == 'staged'


def test_another_staged_version_of_a_secret_file_is_archived_not_lost(m, tmp_path):
    """A file staged as one version and changed on disk to hold a secret: the staged one is content too."""
    work, _, main = with_main(tmp_path)
    (work / 'config.ts').write_text('export const host = "staged";\n')
    git(work, 'add', 'config.ts')
    (work / 'config.ts').write_text('export const token = "' + token() + '";\n')
    (result, row) = decide(m, work, main)
    assert result == ('archive', 'uncommitted changes') and row['secrets'] == 1
    state = state_of(m, work)
    sha = m.archive_commit(str(work), state)
    assert git(work, 'show', sha + '^2:config.ts') == 'export const host = "staged";'
    assert 'config.ts' not in git(work, 'ls-tree', '--name-only', sha)  # the secret goes to .local only
    git(work, 'add', 'config.ts')  # now the index holds the secret itself: it leaves the archive too
    state = state_of(m, work)
    assert state['staged'] == state['head_tree'] and m.archive_commit(str(work), state) == state['head']


def test_planning_writes_no_objects_into_the_tree(m, tmp_path):
    """A preview must not store a dirty tree's files as Git objects (only execute archives them)."""
    work, _, main = with_main(tmp_path)
    (work / 'untracked.bin').write_text('only on disk\n')
    blob = git(work, 'hash-object', 'untracked.bin')
    assert decide(m, work, main)[0] == ('archive', 'uncommitted changes')
    assert subprocess.run(['git', 'cat-file', '-e', blob], cwd=work).returncode != 0


def test_an_edit_git_status_does_not_show_is_still_content(m, tmp_path):
    work, _, main = with_main(tmp_path)
    git(work, 'update-index', '--assume-unchanged', 'a.txt')
    (work / 'a.txt').write_text('local edit\n')
    assert git(work, 'status', '--porcelain') == ''  # status trusts the index flag
    assert decide(m, work, main)[0] == ('archive', 'uncommitted changes')
    assert git(work, 'show', m.archive_commit(str(work), state_of(m, work)) + ':a.txt') == 'local edit'


def test_linked_tree_does_not_carry_its_repository_s_stashes_or_branches(m, tmp_path):
    work, _ = repo(tmp_path)
    stash(work)
    git(work, 'branch', 'other')
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '--detach', str(linked))
    state = state_of(m, linked)
    assert state['stashes'] == [] and state['branches'] == []
    assert m.archive_commit(str(linked), state) == state['head']  # nothing of its own to save


def test_upload_scan_reads_stashes_and_other_parents(m, tmp_path):
    work, _ = repo(tmp_path)
    (work / 'clean.txt').write_text('nothing\n')
    clean = m.archive_commit(str(work), state_of(m, work))
    assert m.upload_findings(str(work), clean) == []
    (work / 'leak.txt').write_text('GITHUB_TOKEN=' + token() + '\n')
    git(work, 'add', 'leak.txt')
    tree = git(work, 'write-tree')
    git(work, 'rm', '-q', '--cached', 'leak.txt')
    (work / 'leak.txt').unlink()
    index = git(work, 'commit-tree', tree, '-p', 'HEAD', '-m', 'index on main')
    wip = git(work, 'commit-tree', tree, '-p', 'HEAD', '-p', index, '-m', 'WIP on main')
    git(work, 'update-ref', '--create-reflog', '-m', 'WIP on main', 'refs/stash', wip)
    sha = m.archive_commit(str(work), state_of(m, work))
    assert {f['File'] for f in m.upload_findings(str(work), sha)} == {'leak.txt'}


def test_upload_scan_leaves_out_what_any_branch_of_origin_holds(m, tmp_path):
    work, _ = repo(tmp_path)
    git(work, 'checkout', '-q', '-b', 'topic')
    (work / 'old.txt').write_text('GITHUB_TOKEN=' + token() + '\n')
    git(work, 'add', 'old.txt')
    git(work, 'commit', '-qm', 'on origin already')
    git(work, 'push', '-q', 'origin', 'topic')
    assert m.upload_findings(str(work), git(work, 'rev-parse', 'HEAD')) == []
    (work / 'new.txt').write_text('GITHUB_TOKEN=' + token() + '\n')
    sha = m.archive_commit(str(work), state_of(m, work))
    assert {f['File'] for f in m.upload_findings(str(work), sha)} <= {'new.txt'}  # new.txt itself is saved apart
    git(work, 'add', 'new.txt')
    git(work, 'commit', '-qm', 'not on origin')
    assert {f['File'] for f in m.upload_findings(str(work), git(work, 'rev-parse', 'HEAD'))} == {'new.txt'}


def partial_clone(tmp_path):
    """A blob:none clone whose origin has moved on: many branches, none of them here."""
    work, origin = repo(tmp_path)
    git(origin, 'config', 'uploadpack.allowFilter', 'true')
    git(origin, 'config', 'uploadpack.allowAnySHA1InWant', 'true')
    part = tmp_path / 'part'
    git(tmp_path, 'clone', '-q', '--filter=blob:none', 'file://' + str(origin), str(part))
    git(work, 'checkout', '-q', '-b', 'later')
    git(work, 'commit', '-q', '--allow-empty', '-m', 'later')
    git(work, 'push', '-q', 'origin', 'later')
    return part, git(work, 'rev-parse', 'HEAD')


def test_upload_scan_does_not_fetch_origin_s_branches_into_a_partial_clone(m, tmp_path):
    part, later = partial_clone(tmp_path)
    (part / 'new.txt').write_text('GITHUB_TOKEN=' + token() + '\n')
    git(part, 'add', 'new.txt')
    git(part, 'commit', '-qm', 'local')
    assert {f['File'] for f in m.upload_findings(str(part), git(part, 'rev-parse', 'HEAD'))} == {'new.txt'}
    gone = subprocess.run(['git', '-C', str(part), 'cat-file', '-e', later], env=dict(os.environ, GIT_NO_LAZY_FETCH='1'),
                          capture_output=True)
    assert gone.returncode


def test_git_started_by_the_sweep_never_tidies_a_tree(m, tmp_path):
    work, _ = repo(tmp_path)
    git(work, 'config', 'gc.auto', '1')
    assert m.git(str(work), 'config', 'gc.auto').stdout.strip() == '0'
    assert m.git(str(work), 'config', 'maintenance.auto').stdout.strip() == 'false'


def test_a_partial_clone_whose_origin_lost_objects_goes_to_the_main_workspace(m, tmp_path, monkeypatch):
    work, _, main = with_main(tmp_path)
    (work / 'a.txt').write_text('edited\n')
    state = state_of(m, work)
    item = {'path': str(work), 'kind': 'clone', 'main': m.canonical(str(main)), 'stored': [],
            'sha': m.archive_commit(str(work), state)}

    def lost(path, sha):
        raise subprocess.SubprocessError('gitleaks failed: ERR [git] fatal: remote error: upload-pack: not our ref ' + sha)
    monkeypatch.setattr(m, 'upload_findings', lost)
    m.store(item, state, '20261222')
    assert item['stored'] == [{'local': m.canonical(str(main)), 'branch': item['branch']}]
    assert git(main, 'rev-parse', item['branch']) == item['sha']


@pytest.mark.parametrize('origin, committer', [
    ('git@git.example.com:team/app.git', 'Dev <dev@example.com>'),
    ('git@github.com:owner/app.git', 'devcloud-sweep <devcloud-sweep@localhost>'),
    (None, 'devcloud-sweep <devcloud-sweep@localhost>')])
def test_only_a_non_github_remote_sees_the_owner_as_committer(m, tmp_path, origin, committer):
    work, _ = repo(tmp_path)
    git(work, 'config', 'user.name', 'Dev')
    git(work, 'config', 'user.email', 'dev@example.com')
    (work / 'a.txt').write_text('edited\n')
    state = state_of(m, work)
    if origin:
        git(work, 'remote', 'set-url', 'origin', origin)
        state['origin'] = origin
    sha = m.archive_commit(str(work), state)
    assert git(work, 'show', '-s', '--format=%cn <%ce>', sha) == committer
    assert git(work, 'show', '-s', '--format=%an', sha) == 'devcloud-sweep'


# --- archive branches -------------------------------------------------------

def test_push_reuses_a_branch_with_the_same_sha_and_avoids_name_clashes(m, tmp_path):
    work, origin = repo(tmp_path)
    (work / 'a.txt').write_text('edited\n')
    sha = m.archive_commit(str(work), state_of(m, work))
    stored = []
    branch = m.push_archive(str(work), sha, '20261221', m.push_urls(str(work)), stored)
    assert branch == 'refs/heads/devcloud-archive/20261221/work' and stored == [{'origin': str(origin), 'branch': branch}]
    assert m.push_archive(str(work), sha, '20261221', m.push_urls(str(work)), []) == branch
    assert git(work, 'for-each-ref', 'refs/remotes') == git(work, 'for-each-ref', 'refs/remotes/origin/main')
    (work / 'a.txt').write_text('edited again\n')
    other = m.archive_commit(str(work), state_of(m, work))
    clash = m.push_archive(str(work), other, '20261221', m.push_urls(str(work)), [])
    assert clash.startswith(branch + '-') and git(origin, 'rev-parse', clash) == other


@pytest.mark.parametrize('name', ['.publish.fdIK', 'a..b', 'topic.lock', 'dot.', '...'])
def test_a_directory_name_git_takes_for_no_branch_is_still_archived(m, tmp_path, name):
    work, origin = repo(tmp_path, name)
    (work / 'a.txt').write_text('edited\n')
    sha = m.archive_commit(str(work), state_of(m, work))
    branch = m.push_archive(str(work), sha, '20261222', m.push_urls(str(work)), [])
    assert git(origin, 'rev-parse', branch) == sha


def test_push_reads_back_from_the_push_url(m, tmp_path):
    work, origin = repo(tmp_path)
    mirror = tmp_path / 'push-target.git'
    git(tmp_path, 'clone', '-q', '--bare', str(origin), str(mirror))
    git(work, 'remote', 'set-url', '--push', 'origin', str(mirror))
    (work / 'a.txt').write_text('edited\n')
    sha = m.archive_commit(str(work), state_of(m, work))
    stored = []
    branch = m.push_archive(str(work), sha, '20261222', m.push_urls(str(work)), stored)
    assert stored == [{'origin': str(mirror), 'branch': branch}] and git(mirror, 'rev-parse', branch) == sha
    assert git(origin, 'for-each-ref', 'refs/heads/devcloud-archive') == ''


def test_each_push_url_is_used_whole_and_on_its_own(m, tmp_path):
    """A URL may hold spaces; a URL that holds the archive already is skipped, the next one still gets it."""
    work, origin = repo(tmp_path)
    spaced = tmp_path / 'team repo.git'
    git(tmp_path, 'clone', '-q', '--bare', str(origin), str(spaced))
    decoy = tmp_path / 'team'  # what splitting that URL at the space would name
    git(tmp_path, 'init', '-q', '--bare', str(decoy))
    git(work, 'remote', 'set-url', '--push', 'origin', str(origin))
    git(work, 'remote', 'set-url', '--add', '--push', 'origin', str(spaced))
    (work / 'a.txt').write_text('edited\n')
    sha = m.archive_commit(str(work), state_of(m, work))
    git(work, 'push', '-q', str(origin), sha + ':refs/heads/devcloud-archive/20261222/work')
    stored = []
    branch = m.push_archive(str(work), sha, '20261222', m.push_urls(str(work)), stored)
    assert stored == [{'origin': str(origin), 'branch': branch}, {'origin': str(spaced), 'branch': branch}]
    assert git(spaced, 'rev-parse', branch) == sha
    assert git(decoy, 'for-each-ref') == ''
    hook = spaced / 'hooks' / 'pre-receive'
    hook.write_text('#!/bin/sh\nexit 1\n')
    hook.chmod(0o755)
    (work / 'a.txt').write_text('edited again\n')
    other = m.archive_commit(str(work), state_of(m, work))
    stored = []
    with pytest.raises(subprocess.CalledProcessError):
        m.push_archive(str(work), other, '20261222', m.push_urls(str(work)), stored)
    assert stored == [{'origin': str(origin), 'branch': branch + '-' + stored[0]['branch'][-8:]}]  # reported though the second refused
    assert git(origin, 'rev-parse', stored[0]['branch']) == other
    rows = [{'kind': 'clone', 'action': 'archive', 'result': 'kept', 'bytes': 5, 'stored': stored + [{'local': '/data/code/main', 'branch': 'b'}]}]
    assert m.destinations(rows) == {'local:' + str(origin) + ', local branch in /data/code/main': {'items': 1, 'bytes': 5}}


def refuse(bare):
    hook = bare / 'hooks' / 'pre-receive'
    hook.write_text('#!/bin/sh\nexit 1\n')
    hook.chmod(0o755)


def to_store(m, work, main=None, origin=None):
    """An edited tree ready for store(): (item, state)."""
    (work / 'a.txt').write_text('edited\n')
    state = state_of(m, work)
    m.merged(m.canonical(str(work)), state)
    state['origin'] = origin or state['origin']
    return {'path': m.canonical(str(work)), 'kind': 'clone', 'main': main and m.canonical(str(main)), 'stored': [],
            'sha': m.archive_commit(str(work), state)}, state


def fake_gh(tmp_path, monkeypatch, script):
    (tmp_path / 'bin').mkdir()
    gh = tmp_path / 'bin' / 'gh'
    gh.write_text(f'#!/bin/sh\necho "$@" > {tmp_path}/gh-args\n{script}\n')
    gh.chmod(0o755)
    monkeypatch.setenv('PATH', f'{gh.parent}:{os.environ["PATH"]}')


def test_a_remote_that_refuses_is_replaced_by_the_owner_s_fork(m, tmp_path, monkeypatch):
    work, origin, main = with_main(tmp_path)
    fork = tmp_path / 'fork.git'
    git(tmp_path, 'clone', '-q', '--bare', str(origin), str(fork))
    refuse(origin)
    fake_gh(tmp_path, monkeypatch, f"""echo '{{"clone_url": "{fork}", "ssh_url": "none"}}'""")
    item, state = to_store(m, work, main, 'https://github.com/upstream/proj.git')
    m.store(item, state, '20261222')
    assert item['stored'] == [{'fork': str(fork), 'branch': item['branch']}]
    assert git(fork, 'rev-parse', item['branch']) == item['sha']
    assert git(main, 'for-each-ref', 'refs/heads/devcloud-archive') == ''
    assert ' repos/upstream/proj/forks ' in (tmp_path / 'gh-args').read_text()


@pytest.mark.parametrize('origin, push', [
    ('git@github.com:openclaw/proj.git', None), ('https://github.com/OpenClaw/proj', None),
    ('ssh://git@github.com:22/openclaw/proj.git', None), ('https://example.com/a/b.git', 'https://github.com/openclaw/proj.git')])
def test_nothing_is_pushed_into_the_openclaw_organization_even_with_permission(m, tmp_path, monkeypatch, origin, push):
    work, bare, main = with_main(tmp_path)  # its origin would take the push
    fork = tmp_path / 'fork.git'
    git(tmp_path, 'clone', '-q', '--bare', str(bare), str(fork))
    fake_gh(tmp_path, monkeypatch, f"""echo '{{"clone_url": "{fork}", "ssh_url": "{fork}"}}'""")
    item, state = to_store(m, work, main, origin)
    if push:
        monkeypatch.setattr(m, 'push_urls', lambda path: [str(bare), push])
    m.store(item, state, '20261222')
    assert item['stored'] == [{'fork': str(fork), 'branch': item['branch']}]
    assert git(bare, 'for-each-ref', 'refs/heads/devcloud-archive') == ''
    assert ' repos/openclaw/proj/forks ' in (tmp_path / 'gh-args').read_text().lower()


@pytest.mark.parametrize('stderr, stays', [('gh: Forking is disabled (HTTP 403)', False),
                                           ('gh: API rate limit exceeded (HTTP 403)', True),
                                           ('error connecting to api.github.com', True)])
def test_without_a_fork_the_archive_goes_to_the_main_workspace_unless_forking_may_work_later(
        m, tmp_path, monkeypatch, stderr, stays):
    work, origin, main = with_main(tmp_path)
    refuse(origin)
    fake_gh(tmp_path, monkeypatch, f"echo '{stderr}' >&2; exit 1")
    item, state = to_store(m, work, main, 'git@github.com:upstream/proj.git')
    if stays:
        with pytest.raises(m.Keep, match='next round tries again'):
            m.store(item, state, '20261222')
        assert item['stored'] == []
    else:
        m.store(item, state, '20261222')
        assert item['stored'] == [{'local': item['main'], 'branch': item['branch']}]


def test_a_push_that_may_work_later_keeps_the_tree_for_the_next_round(m, tmp_path):
    work, _, main = with_main(tmp_path)
    git(work, 'remote', 'set-url', '--push', 'origin', 'https://127.0.0.1:9/team/proj.git')  # connection refused
    item, state = to_store(m, work, main)
    with pytest.raises(m.Keep, match='push failed, next round tries again') as kept:
        m.store(item, state, '20261222')
    assert not isinstance(kept.value, m.Report) and item['stored'] == []


def test_only_a_missing_permission_or_repository_counts_as_refused(m):
    for text in ('remote: Permission to a/b.git denied to me.', 'git@github.com: Permission denied (publickey).',
                 "fatal: could not read Username for 'https://x': terminal prompts disabled",
                 "fatal: repository 'https://github.com/a/b/' not found", 'ERROR: Repository not found.',
                 "fatal: '/gone.git' does not appear to be a git repository",
                 ' ! [remote rejected] x -> y (pre-receive hook declined)'):
        assert m.REFUSED.search(text), text
    for text in ('ssh: connect to host x port 22: Connection timed out\nfatal: Could not read from remote repository.\n'
                 'Please make sure you have the correct access rights\nand the repository exists.',
                 'fatal: unable to access: The requested URL returned error: 502', 'Could not resolve host: github.com'):
        assert not m.REFUSED.search(text), text


def test_local_archive_goes_into_the_main_workspace(m, tmp_path):
    work, _, main = with_main(tmp_path)
    (work / 'note.txt').write_text('only here')
    path = m.canonical(str(work))
    state = state_of(m, path)
    sha = m.archive_commit(path, state)
    row = {'path': path, 'kind': 'clone', 'main': m.canonical(str(main))}
    branch, where = m.local_archive(row, state, sha, '20261222')
    assert branch == 'refs/heads/devcloud-archive/20261222/work' and where == m.canonical(str(main))
    assert git(main, 'show', branch + ':note.txt') == 'only here'


def test_local_archive_of_a_linked_tree_is_a_branch_of_its_repository(m, tmp_path):
    work, _ = repo(tmp_path)
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '--detach', str(linked))
    (linked / 'note.txt').write_text('only here')
    path = m.canonical(str(linked))
    state = state_of(m, path)
    sha = m.archive_commit(path, state)
    branch, _ = m.local_archive({'path': path, 'kind': 'linked', 'main': state['main']}, state, sha, '20261222')
    assert git(work, 'show', branch + ':note.txt') == 'only here'


# --- removal ----------------------------------------------------------------

def saved_of(m, path):
    """A tree's state as execute() saves it, with the fingerprint remove() checks."""
    state = state_of(m, path)
    state['print'] = m.fingerprint(m.canonical(str(path)), state)
    return state


def remove(m, path, kind, saved=None, trees=None):
    row = {'path': m.canonical(str(path)), 'kind': kind}
    m.remove(row, trees if trees is not None else {row['path']: kind}, [(row, saved or saved_of(m, path))], evidence(m))


def test_dirty_linked_worktree_is_removed_through_git_after_saving(m, tmp_path):
    work, _ = repo(tmp_path)
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '--detach', str(linked))
    (linked / 'dirty.txt').write_text('saved elsewhere first')
    age(tmp_path)
    remove(m, linked, 'linked')
    assert not linked.exists() and git(work, 'worktree', 'list').count('\n') == 0


def test_locked_linked_worktree_is_refused_by_git(m, tmp_path):
    work, _ = repo(tmp_path)
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '--detach', str(linked))
    git(work, 'worktree', 'lock', str(linked))
    age(tmp_path)
    with pytest.raises(m.Keep, match='locked'):
        remove(m, linked, 'linked')
    assert linked.exists()


def test_linked_tree_with_a_foreign_registration_is_never_removed(m, tmp_path):
    work, _ = repo(tmp_path)
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '--detach', str(linked))
    other = tmp_path / 'other'
    git(work, 'worktree', 'add', '-q', '--detach', str(other))
    (work / '.git' / 'worktrees' / 'linked' / 'gitdir').write_text(str(other / '.git') + '\n')
    age(tmp_path)
    with pytest.raises(m.Keep, match='registration names another directory'):
        remove(m, linked, 'linked')
    assert linked.exists() and other.exists()


def execute(m, tmp_path, monkeypatch, rows, trees):
    monkeypatch.delenv('BB_CLI', raising=False)
    m.execute(rows, trees, '20261222', tmp_path / 'log.jsonl')
    return rows


def test_a_registration_that_changes_after_planning_goes_on_the_owner_s_list(m, tmp_path, monkeypatch):
    work, _ = repo(tmp_path)
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '--detach', str(linked))
    (linked / 'dirty.txt').write_text('x')
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    (work / '.git' / 'worktrees' / 'linked' / 'gitdir').write_text(str(elsewhere / '.git') + '\n')
    age(tmp_path)
    path = m.canonical(str(linked))
    [row] = execute(m, tmp_path, monkeypatch, [{'path': path, 'kind': 'linked', 'action': 'archive',
                                                  'main': m.canonical(str(work))}], {path: 'linked'})
    assert row['action'] == 'report' and row['result'] == 'kept' and linked.exists()


def test_a_tree_git_cannot_read_at_execute_time_goes_on_the_owner_s_list(m, tmp_path, monkeypatch):
    work, _ = repo(tmp_path)
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '--detach', str(linked))
    shutil.rmtree(work / '.git' / 'worktrees' / 'linked')
    age(tmp_path)
    path = m.canonical(str(linked))
    [row] = execute(m, tmp_path, monkeypatch, [{'path': path, 'kind': 'linked', 'action': 'archive',
                                                  'main': m.canonical(str(work))}], {path: 'linked'})
    assert row['action'] == 'report' and row['result'] == 'kept' and row['reason'].startswith('Git cannot read')
    assert linked.exists()


def test_a_proc_failure_after_saving_keeps_the_tree_with_what_it_saved(m, tmp_path, monkeypatch):
    work, _, main = with_main(tmp_path)
    git(work, 'remote', 'remove', 'origin')
    (work / 'note.txt').write_text('only here')
    age(tmp_path)
    path, real, calls = m.canonical(str(work)), m.process_paths, []

    def flaky():
        calls.append(1)
        if len(calls) > 1:  # the last check before deleting
            raise m.Abort('/proc scan failed at /proc/1: denied')
        return real()
    monkeypatch.setattr(m, 'process_paths', flaky)
    rows = [{'path': path, 'kind': 'clone', 'action': 'archive', 'main': m.canonical(str(main)), 'bytes': 7},
            {'path': path + '-b', 'kind': 'clone', 'action': 'delete', 'main': path}]
    with pytest.raises(m.Abort):
        execute(m, tmp_path, monkeypatch, rows, {path: 'clone'})
    assert rows[0]['result'] == 'kept' and rows[0]['reason'].startswith('round stopped before deleting')
    assert rows[0]['stored'] == [{'local': m.canonical(str(main)), 'branch': rows[0]['branch']}]
    assert rows[1]['result'] == 'not run'
    assert git(main, 'show', rows[0]['branch'] + ':note.txt') == 'only here' and work.exists()
    assert m.destinations(rows) == {'local branch in ' + m.canonical(str(main)): {'items': 1, 'bytes': 7}}


def test_a_proc_failure_during_execute_stops_there_and_keeps_the_results(m, tmp_path, monkeypatch):
    work, _ = repo(tmp_path)
    age(work)
    path = m.canonical(str(work))

    def broken():
        raise m.Abort('/proc scan failed at /proc/1: denied')
    monkeypatch.setattr(m, 'process_paths', broken)
    rows = [{'path': path, 'kind': 'clone', 'action': 'delete', 'main': path},
            {'path': path + '-b', 'kind': 'clone', 'action': 'archive', 'main': path},
            {'path': path + '-c', 'kind': 'clone', 'action': 'keep', 'reason': 'in use: process 1'}]
    with pytest.raises(m.Abort):
        execute(m, tmp_path, monkeypatch, rows, {path: 'clone'})
    assert [r.get('result') for r in rows] == ['not run', 'not run', None] and work.exists()


def test_linked_tree_git_cannot_read_is_never_deleted_by_hand(m, tmp_path):
    work, _ = repo(tmp_path)
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '--detach', str(linked))
    saved = saved_of(m, linked)
    shutil.rmtree(work / '.git' / 'worktrees' / 'linked')
    age(tmp_path)
    with pytest.raises(m.Keep, match='Git cannot read'):
        remove(m, linked, 'linked', saved)
    assert linked.exists()


def test_main_repository_with_registered_worktrees_stays(m, tmp_path):
    work, _ = repo(tmp_path)
    git(work, 'worktree', 'add', '-q', '--detach', str(tmp_path / 'linked'))
    age(tmp_path)
    assert decide(m, work)[0] == ('keep', 'main workspace: has linked worktrees')
    with pytest.raises(m.Keep, match='has linked worktrees'):
        remove(m, work, 'clone', trees={})
    assert work.exists()


def test_recheck_before_delete_counts_git_metadata_and_new_files(m, tmp_path):
    """The same 14-day check as planning: the sweep's own writes are objects only."""
    work, _ = repo(tmp_path)
    age(work)
    saved = saved_of(m, work)
    (work / '.git' / 'objects' / 'pack' / 'fetched.pack').write_text('what a fetch writes')
    meta, _ = repo(tmp_path, 'meta')
    age(meta)
    git(meta, 'update-ref', 'refs/heads/topic', 'HEAD')
    with pytest.raises(m.Keep, match='changed after it was saved|modified within 14 days'):
        remove(m, meta, 'clone', trees={})
    other, _ = repo(tmp_path, 'other')
    age(other)
    (other / 'late.txt').write_text('written after planning')
    with pytest.raises(m.Keep, match='modified within 14 days'):
        remove(m, other, 'clone', trees={})
    remove(m, work, 'clone', saved, trees={})
    assert not work.exists() and other.exists()


def test_a_tree_that_changed_after_saving_stays(m, tmp_path):
    work, _ = repo(tmp_path)
    age(work)
    saved = saved_of(m, work)
    git(work, 'commit', '-q', '--allow-empty', '-m', 'committed while the round ran')
    with pytest.raises(m.Keep, match='changed after it was saved'):
        remove(m, work, 'clone', saved, trees={})
    assert work.exists()


@pytest.mark.parametrize('change', [
    lambda w: (w / 'a.txt').write_text('b\n'),          # same status (M), other content
    lambda w: (w / '.env').write_text('GITHUB_TOKEN=' + token()[::-1] + '\n'),  # the secret changed
])
def test_content_that_changed_after_saving_keeps_the_tree(m, tmp_path, change):
    work, _ = repo(tmp_path)
    (work / 'a.txt').write_text('c\n')
    (work / '.env').write_text('GITHUB_TOKEN=' + token() + '\n')
    saved = saved_of(m, work)
    assert saved['secrets'] == ['.env']
    change(work)
    age(work)
    with pytest.raises(m.Keep, match='changed after it was saved'):
        remove(m, work, 'clone', saved, trees={})
    assert work.exists()


def test_a_process_that_starts_during_the_round_keeps_the_tree(m, tmp_path):
    work, _ = repo(tmp_path)
    age(work)
    saved = saved_of(m, work)
    sleeper = subprocess.Popen(['sleep', '60'], cwd=work)
    try:
        with pytest.raises(m.Keep, match='in use: process'):
            remove(m, work, 'clone', saved, trees={})
    finally:
        sleeper.kill()
        sleeper.wait()
    assert work.exists()


# --- plan, discovery and tmp ------------------------------------------------

def test_plan_keeps_main_workspaces_and_reports_the_archive_destination(m, tmp_path, monkeypatch):
    work, origin, main = with_main(tmp_path)
    (work / 'a.txt').write_text('edit')
    age(tmp_path)
    monkeypatch.setattr(m, 'CODE_ROOT', m.canonical(str(tmp_path / 'code')))
    c = lambda p: m.canonical(str(p))
    rows = {r['path']: r for r in m.plan({c(work): 'clone', c(main): 'clone'}, evidence(m), m.Paths([]), time.time())}
    assert rows[c(main)]['reason'] == 'main workspace: top-level repository of ' + c(tmp_path / 'code')
    assert rows[c(work)]['action'] == 'archive' and rows[c(work)]['origin'] == str(origin)
    assert m.destinations(list(rows.values())) == {'local:' + str(origin): {'items': 1, 'bytes': rows[c(work)]['bytes']}}


def test_discovery_finds_clones_linked_trees_and_submodules_but_not_tool_stores(m, tmp_path, monkeypatch):
    work, _ = repo(tmp_path)
    git(work, 'worktree', 'add', '-q', '--detach', str(tmp_path / 'linked'))
    repo(tmp_path / 'node_modules', 'pkg', remote=False)
    repo(tmp_path / 'store', 'cached', remote=False)
    sub = work / 'vendor' / 'lib'
    sub.mkdir(parents=True)
    (sub / '.git').write_text('gitdir: ../../.git/modules/lib\n')
    monkeypatch.setattr(m, 'SCAN_ROOTS', [str(tmp_path)])
    monkeypatch.setattr(m, 'SKIP_PATHS', [str(tmp_path / 'store')])
    c = m.canonical
    assert m.discover() == {c(str(work)): 'clone', c(str(tmp_path / 'linked')): 'linked', c(str(sub)): 'submodule'}


def with_submodule(tmp_path):
    """A merged clone with a checked-out submodule `lib` from its own origin, and a main workspace."""
    lib, lib_origin = repo(tmp_path / 'libs', 'lib')
    # Its own first commit: the same content in the same second would make lib and main one project.
    git(lib, 'commit', '-q', '--amend', '-m', 'lib')
    git(lib, 'push', '-qf', 'origin', 'main')
    work, origin, main = with_main(tmp_path)
    git(work, 'submodule', 'add', '-q', str(lib_origin), 'lib')
    git(work, 'commit', '-qm', 'add lib')
    git(work, 'push', '-q', 'origin', 'main')
    return work, main, lib_origin


def sweep(m, tmp_path, monkeypatch, *trees):
    """Plan and execute a round over the given {path: kind}, everything aged first."""
    age(tmp_path)
    monkeypatch.setattr(m, 'CODE_ROOT', m.canonical(str(tmp_path / 'code')))
    trees = {m.canonical(str(path)): kind for path, kind in trees}
    rows = m.plan(trees, evidence(m), m.Paths([]), time.time())
    planned = {r['path']: (r['action'], r['reason']) for r in rows}
    execute(m, tmp_path, monkeypatch, rows, trees)
    return {r['path']: r for r in rows}, planned


@pytest.mark.parametrize('linked', [False, True])
def test_a_submodule_s_work_is_archived_in_its_own_origin_before_the_tree_goes(m, tmp_path, monkeypatch, linked):
    work, main, lib_origin = with_submodule(tmp_path)
    kind = 'clone'
    if linked:
        git(main, 'pull', '-q', '--ff-only')
        work, kind = tmp_path / 'linked', 'linked'
        git(main, 'worktree', 'add', '-q', '--detach', str(work))
        git(work, 'submodule', 'update', '-q', '--init')
    (work / 'lib' / 'wip.txt').write_text('only in the submodule')
    c = m.canonical(str(work))
    rows, planned = sweep(m, tmp_path, monkeypatch, (work, kind), (work / 'lib', 'submodule'), (main, 'clone'))
    assert planned[c] == ('archive', 'submodule: uncommitted changes') and rows[c]['result'] == 'removed', rows[c]
    [lib] = rows[c]['subs']
    assert git(lib_origin, 'show', lib['sha'] + ':wip.txt') == 'only in the submodule'
    assert lib['stored'] == [{'origin': str(lib_origin), 'branch': lib['branch']}] and 'stored' not in rows[c]
    assert not work.exists()


def test_a_submodule_that_cannot_be_stored_keeps_the_whole_tree(m, tmp_path, monkeypatch):
    work, main, lib_origin = with_submodule(tmp_path)
    (work / 'lib' / 'wip.txt').write_text('only in the submodule')
    hook = lib_origin / 'hooks' / 'pre-receive'
    hook.write_text('#!/bin/sh\nexit 1\n')
    hook.chmod(0o755)
    c = m.canonical(str(work))
    rows, _ = sweep(m, tmp_path, monkeypatch, (work, 'clone'), (work / 'lib', 'submodule'), (main, 'clone'))
    assert rows[c]['action'] == 'report' and rows[c]['result'] == 'kept', rows[c]
    assert (work / 'lib' / 'wip.txt').exists()


def test_a_change_in_a_submodule_is_activity_of_the_tree(m, tmp_path):
    work, _, _ = with_submodule(tmp_path)
    age(tmp_path)
    (work / 'lib' / 'a.txt').write_text('today')
    c = m.canonical(str(work))
    latest, _ = m.activity(c, 'clone', {c: 'clone', c + '/lib': 'submodule'})
    assert time.time() - latest < m.IDLE


def test_excluded_stores_are_not_discovered_but_the_bb_worktree_root_is(m, tmp_path, monkeypatch):
    bb = tmp_path / 'bb'
    worktrees = bb / 'plugins' / 'wt'
    for parent, name in ((bb / 'artifacts', 'a'), (worktrees, 'thr_x-1'), (tmp_path / 'backup-1', 'b'),
                         (tmp_path / 'home' / 'user', 'c'), (tmp_path / 'code', 'd')):
        repo(parent, name, remote=False)
    monkeypatch.setattr(m, 'SCAN_ROOTS', [str(tmp_path), str(worktrees)])
    monkeypatch.setattr(m, 'SKIP_PATHS', [str(bb), str(tmp_path / 'backup-*'), str(tmp_path / 'home' / '*')])
    assert set(m.discover()) == {m.canonical(str(worktrees / 'thr_x-1')), m.canonical(str(tmp_path / 'code' / 'd'))}


@pytest.fixture
def tmp(m, tmp_path, monkeypatch):
    folder = tmp_path / 'tmp'
    folder.mkdir()
    monkeypatch.setattr(m, 'TMP_ROOTS', [str(folder)])
    return folder


def test_tmp_items_unchanged_for_14_days_go_in_use_or_not(m, tmp_path, tmp, monkeypatch):
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'keep.txt').write_text('not in tmp')
    for name in ('systemd-private-abc-x.service-1', '.X11-unix', 'plain', 'mixed'):
        (tmp / name).mkdir()
    (tmp / 'file.log').write_text('x' * 5000)
    (tmp / 'link').symlink_to(outside)
    age(tmp_path)
    (tmp / 'mixed' / 'new.txt').write_text('written today')
    os.utime(tmp / 'mixed', (OLD, OLD))
    sleeper = subprocess.Popen(['sleep', '60'], cwd=tmp / 'plain')
    try:
        rows = m.plan({}, evidence(m), m.process_paths(), time.time())
        assert (tmp / 'plain').exists()  # planning deletes nothing
        execute(m, tmp_path, monkeypatch, rows, {})
    finally:
        sleeper.kill()
        sleeper.wait()
    assert sorted(os.listdir(tmp)) == ['mixed', 'systemd-private-abc-x.service-1']
    assert (outside / 'keep.txt').exists()  # a link goes, its target stays
    report = m.tmp_report(rows)
    assert (report['items'], report['delete_items']) == (6, 4) and report['top'][0]['path'].endswith('file.log')


def test_a_tmp_item_written_after_planning_stays(m, tmp_path, tmp, monkeypatch):
    (tmp / 'plain').mkdir()
    age(tmp_path)
    rows = m.plan({}, evidence(m), m.Paths([]), time.time())
    (tmp / 'plain' / 'late.txt').write_text('now')
    execute(m, tmp_path, monkeypatch, rows, {})
    assert (tmp / 'plain' / 'late.txt').exists() and rows[0]['result'] == 'kept'


def test_git_trees_in_tmp_are_archived_when_they_can_and_go_either_way(m, tmp_path, tmp, monkeypatch):
    main, origin = repo(tmp_path / 'code', 'main')
    box = tmp / 'box'
    box.mkdir()
    clone, linked = box / 'clone', box / 'linked'
    git(tmp_path, 'clone', '-q', str(origin), str(clone))
    (clone / 'wip.txt').write_text('only here')
    git(main, 'worktree', 'add', '-q', '--detach', str(linked))
    (linked / 'wip.txt').write_text('linked work')
    lonely, _ = repo(tmp, 'lonely', remote=False)
    (lonely / 'b.txt').write_text('unrelated')
    git(lonely, 'commit', '-q', '--amend', '-m', 'own history')
    c = lambda p: m.canonical(str(p))
    rows, _ = sweep(m, tmp_path, monkeypatch, (main, 'clone'), (clone, 'clone'), (linked, 'linked'), (lonely, 'clone'))
    assert os.listdir(tmp) == [] and main.exists(), rows
    shas = {item['path']: item['sha'] for item in rows[c(box)]['subs']}
    assert git(origin, 'show', shas[c(clone)] + ':wip.txt') == 'only here'
    assert git(origin, 'show', shas[c(linked)] + ':wip.txt') == 'linked work'
    assert git(main, 'worktree', 'list').count('\n') == 0
    assert m.tmp_report(list(rows.values()))['lost'] == [
        {'path': c(lonely), 'reason': 'no remote and no main workspace'}]


def test_a_tmp_item_that_fails_to_save_stays_for_the_next_round(m, tmp_path, tmp, monkeypatch):
    main, origin = repo(tmp_path / 'code', 'main')
    clone = tmp / 'clone'
    git(tmp_path, 'clone', '-q', str(origin), str(clone))
    (clone / 'wip.txt').write_text('only here')

    def full(*_):
        raise OSError(28, 'No space left on device')
    monkeypatch.setattr(m, 'archive_commit', full)
    rows, planned = sweep(m, tmp_path, monkeypatch, (main, 'clone'), (clone, 'clone'))
    c = m.canonical(str(clone))
    assert planned[c][0] == 'delete' and rows[c]['result'] == 'kept' and (clone / 'wip.txt').exists()


def test_a_tmp_repository_goes_after_the_trees_that_need_it_and_stays_while_one_stays(m, tmp_path, tmp, monkeypatch):
    main, origin = repo(tmp_path / 'code', 'main')
    c = lambda p: m.canonical(str(p))
    trees = [(main, 'clone')]
    for lender, borrower in ((tmp / 'a-lender', tmp / 'z-borrower'), (tmp / 'b-lender', tmp_path / 'outside'),
                             (tmp / 'c-lender', tmp / 'recent')):
        git(tmp_path, 'clone', '-q', str(origin), str(lender))
        git(tmp_path, 'clone', '-q', '--shared', str(lender), str(borrower))
        git(borrower, 'remote', 'set-url', 'origin', str(origin))
        git(borrower, 'commit', '-q', '--allow-empty', '-m', 'own ' + borrower.name)
        trees += [(lender, 'clone'), (borrower, 'clone')]
    real = m.tmp_activity
    monkeypatch.setattr(m, 'tmp_activity', lambda path, trees: (time.time(), 0) if path.endswith('recent') else real(path, trees))
    rows, planned = sweep(m, tmp_path, monkeypatch, *trees)
    assert rows[c(tmp / 'a-lender')]['result'] == rows[c(tmp / 'z-borrower')]['result'] == 'removed'
    [saved] = rows[c(tmp / 'z-borrower')]['subs']  # its objects were still there when it was archived
    assert git(origin, 'log', '-1', '--format=%s', saved['sha']) == 'own z-borrower'
    assert planned[c(tmp / 'b-lender')] == ('report', 'tmp: a Git tree that stays needs it: ' + c(tmp_path / 'outside'))
    assert planned[c(tmp / 'c-lender')] == ('report', 'tmp: a Git tree that stays needs it: ' + c(tmp / 'recent'))
    assert (tmp / 'b-lender').exists() and (tmp / 'c-lender').exists()


def test_a_tmp_repository_stays_when_the_tree_that_needs_it_failed_to_go(m, tmp_path, tmp, monkeypatch):
    main, origin = repo(tmp_path / 'code', 'main')
    lender, borrower = tmp / 'lender', tmp / 'borrower'
    git(tmp_path, 'clone', '-q', str(origin), str(lender))
    git(tmp_path, 'clone', '-q', '--shared', str(lender), str(borrower))
    git(borrower, 'remote', 'set-url', 'origin', str(origin))
    (borrower / 'wip.txt').write_text('only here')

    def full(*_):
        raise OSError(28, 'No space left on device')
    monkeypatch.setattr(m, 'archive_commit', full)
    rows, planned = sweep(m, tmp_path, monkeypatch, (main, 'clone'), (lender, 'clone'), (borrower, 'clone'))
    row = rows[m.canonical(str(lender))]
    assert planned[row['path']][0] == 'delete' and row['action'] == 'report' and lender.exists(), row


def test_a_tmp_clone_without_a_main_workspace_is_pushed_first_and_goes_when_nothing_takes_it(m, tmp_path, tmp, monkeypatch):
    taken, origin = repo(tmp, 'taken')
    refused, refusing = repo(tmp, 'refused')
    copy, _ = repo(tmp, 'copy')  # its origin is in tmp: no place to keep anything
    for work in (taken, refused, copy):
        (work / 'wip.txt').write_text('only here')
        git(work, 'commit', '-q', '--amend', '-m', 'own history of ' + work.name)
    (taken / '.env').write_text('GITHUB_TOKEN=' + token() + '\n')
    outside = tmp_path / 'remotes'
    outside.mkdir()
    for bare, work in ((origin, taken), (refusing, refused)):
        git(work, 'remote', 'set-url', 'origin', str(shutil.move(bare, outside / bare.name)))
    refuse(outside / refusing.name)
    rows, _ = sweep(m, tmp_path, monkeypatch, *((w, 'clone') for w in (taken, refused, copy)))
    assert not any(work.exists() for work in (taken, refused, copy)), rows
    c = lambda p: m.canonical(str(p))
    [saved] = rows[c(taken)]['subs']
    assert git(outside / origin.name, 'show', saved['sha'] + ':wip.txt') == 'only here'
    assert '.env' not in git(outside / origin.name, 'show', saved['sha'] + ':')
    assert sorted((x['path'], x['reason']) for x in m.tmp_report(list(rows.values()))['lost']) == [
        (c(copy), 'no remote and no main workspace'),
        (c(refused), 'no remote takes it and it has no main workspace'),
        (c(taken), 'no main workspace found for its secrets')]


def test_a_mount_inside_a_tmp_item_is_never_deleted_through(m, tmp, monkeypatch):
    (tmp / 'plain' / 'mnt').mkdir(parents=True)
    age(tmp)
    point = m.canonical(str(tmp / 'plain' / 'mnt'))
    monkeypatch.setattr(m, 'mount_table', lambda text: [('0:1', '/', point)])
    [row] = m.plan({}, evidence(m), m.Paths([]), time.time())
    assert (row['action'], row['reason']) == ('report', 'tmp: a file system is mounted at ' + point)


def test_inherited_git_location_variables_do_not_redirect_the_sweep(m, tmp_path, monkeypatch):
    work, _ = repo(tmp_path)
    other, _ = repo(tmp_path, 'other', remote=False)
    monkeypatch.setenv('GIT_DIR', str(other / '.git'))
    monkeypatch.setenv('GIT_INDEX_FILE', str(other / '.git' / 'index'))
    state = m.git_state(m.canonical(str(work)))
    assert state['gitdir'] == m.canonical(str(work / '.git')) and state['origin']


def test_suite_starts_without_git_location_variables():
    """tests/conftest.py clears what a Git hook exports, so fixtures cannot touch this repository."""
    local = subprocess.run(['git', 'rev-parse', '--local-env-vars'], capture_output=True, text=True).stdout.split()
    assert local and not set(local) & set(os.environ)


def test_main_repository_with_only_vanished_worktrees_is_decided_normally(m, tmp_path):
    work, origin, main = with_main(tmp_path)
    git(work, 'worktree', 'add', '-q', '--detach', str(tmp_path / 'gone'))
    shutil.rmtree(tmp_path / 'gone')
    assert decide(m, work, main)[0] == ('delete', 'merged: in origin default branch')


@pytest.mark.parametrize('url, expected', [
    ('https://github.com/Owner/Repo.git', 'github.com/Owner/Repo'),
    ('https://user:token@git.woa.com/group/sub/repo.git', 'git.woa.com/group/sub/repo'),
    ('git@github.com:owner/repo.git', 'github.com/owner/repo'),
    ('ssh://git@git.example.com:2222/team/repo', 'git.example.com/team/repo'),
    ('/data/system-tmp/remote.git', 'local:/data/system-tmp/remote.git'),
])
def test_push_destination_is_host_and_repository_without_credentials(m, url, expected):
    assert m.destination(url) == expected


def test_report_urls_drop_credentials(m):
    assert m.redact('To https://user:ghp_secret@github.com/o/r.git rejected') == 'To https://github.com/o/r.git rejected'
