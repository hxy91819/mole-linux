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


def evidence(m, threads=None, sources=None):
    threads = {m.canonical(p): r for p, r in (threads or {}).items()}
    return {'threads': m.Paths(threads, threads), 'sources': sources or {}, 'status': 'complete'}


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

def fake_bb(m, monkeypatch, threads, projects=(), page=2):
    monkeypatch.setattr(m, 'bb_command', lambda: ['bb'])
    monkeypatch.setattr(m, 'BB_PAGE', page)
    calls = []

    def bb_json(_bb, *args):
        calls.append(args)
        if args[:2] == ('project', 'list'):
            return list(projects)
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
    assert ev['status'].startswith('partial') and not ev['threads'].items and not ev['sources']


def test_threads_already_read_count_when_a_later_bb_query_fails(m, monkeypatch, tmp_path):
    threads = [thread(i, tmp_path / str(i)) for i in range(3)]
    fake_bb(m, monkeypatch, threads)
    good = m.bb_json

    def failing(bb, *args):
        if args[:2] == ('project', 'list') or int(args[args.index('--offset') + 1]) >= 2:
            raise OSError('bb: timed out')
        return good(bb, *args)
    monkeypatch.setattr(m, 'bb_json', failing)
    ev = m.thread_evidence(time.time())
    assert ev['status'].startswith('partial: thread list: bb: timed out; project list')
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
    latest, size = m.activity(str(work), 'clone')
    assert time.time() - latest > m.IDLE and size > 0
    assert m.in_use(m.canonical(str(work)), evidence(m), m.Paths([]), latest, time.time()) is None
    thirteen = time.time() - 13 * 86400
    os.utime(work / 'deep' / 'er' / 'f', (thirteen, thirteen))
    latest, _ = m.activity(str(work), 'clone')
    assert m.in_use(m.canonical(str(work)), evidence(m), m.Paths([]), latest, time.time()) == 'modified within 14 days'


def test_fetched_objects_and_nested_trees_are_not_activity(m, tmp_path):
    work, _ = repo(tmp_path)
    inner, _ = repo(work, 'inner', remote=False)
    age(work)
    (work / '.git' / 'objects' / 'new').write_text('pack')
    (inner / 'a.txt').write_text('changed')
    latest, _ = m.activity(str(work), 'clone', {str(work), str(inner)})
    assert time.time() - latest > m.IDLE


def test_linked_tree_counts_its_gitdir(m, tmp_path):
    work, _ = repo(tmp_path)
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '-b', 'side', str(linked))
    age(tmp_path)
    git(linked, 'commit', '-q', '--allow-empty', '-m', 'only metadata changes')
    latest, _ = m.activity(str(linked), 'linked')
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
    latest, _ = m.activity(m.canonical(str(linked)), 'linked')
    assert time.time() - latest < m.IDLE


# --- main workspaces --------------------------------------------------------

def test_main_workspaces_are_project_sources_top_level_code_repos_and_repos_with_worktrees(m, tmp_path, monkeypatch):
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
    mains = m.main_workspaces(trees, evidence(m, sources={c(source): 'BB project source proj_x'}))
    assert mains == {c(top): 'top-level repository of ' + c(code), c(source): 'BB project source proj_x',
                     c(holder): 'has linked worktrees'}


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


def test_no_origin_with_a_main_workspace_is_archived_locally(m, tmp_path):
    work, _, main = with_main(tmp_path)
    git(work, 'remote', 'remove', 'origin')
    git(work, 'commit', '-q', '--allow-empty', '-m', 'local only')
    assert decide(m, work, main)[0] == ('archive', 'no origin')


def test_a_dirty_tree_still_learns_origin_s_default_branch_for_the_upload_scan(m, tmp_path):
    work, origin, _ = with_main(tmp_path)
    (work / 'a.txt').write_text('edit')
    state = state_of(m, work)
    assert m.merged(m.canonical(str(work)), state) == (False, 'uncommitted changes')
    assert state['remote_default'] == git(origin, 'rev-parse', 'main')


def test_without_a_main_workspace_the_tree_is_reported(m, tmp_path):
    work, _ = repo(tmp_path, 'lonely', remote=False)
    (work / 'b.txt').write_text('own history\n')
    git(work, 'add', 'b.txt')
    git(work, 'commit', '-qm', 'own')
    assert decide(m, work)[0] == ('report', 'no main workspace found (same origin or shared root commit)')
    merged_clone, _ = repo(tmp_path, 'merged')
    assert decide(m, merged_clone)[0][0] == 'report'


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
    base = git(work, 'rev-parse', 'HEAD')
    (work / 'clean.txt').write_text('nothing\n')
    clean = m.archive_commit(str(work), state_of(m, work))
    assert m.upload_findings(str(work), clean, base) == []
    (work / 'leak.txt').write_text('GITHUB_TOKEN=' + token() + '\n')
    git(work, 'add', 'leak.txt')
    tree = git(work, 'write-tree')
    git(work, 'rm', '-q', '--cached', 'leak.txt')
    (work / 'leak.txt').unlink()
    index = git(work, 'commit-tree', tree, '-p', 'HEAD', '-m', 'index on main')
    wip = git(work, 'commit-tree', tree, '-p', 'HEAD', '-p', index, '-m', 'WIP on main')
    git(work, 'update-ref', '--create-reflog', '-m', 'WIP on main', 'refs/stash', wip)
    sha = m.archive_commit(str(work), state_of(m, work))
    assert {f['File'] for f in m.upload_findings(str(work), sha, base)} == {'leak.txt'}


# --- archive branches -------------------------------------------------------

def test_push_reuses_a_branch_with_the_same_sha_and_avoids_name_clashes(m, tmp_path):
    work, origin = repo(tmp_path)
    (work / 'a.txt').write_text('edited\n')
    sha = m.archive_commit(str(work), state_of(m, work))
    branch, urls = m.push_archive(str(work), sha, '20261221')
    assert branch == 'refs/heads/devcloud-archive/20261221/work' and urls == [str(origin)]
    assert m.push_archive(str(work), sha, '20261221')[0] == branch
    assert git(work, 'for-each-ref', 'refs/remotes') == git(work, 'for-each-ref', 'refs/remotes/origin/main')
    (work / 'a.txt').write_text('edited again\n')
    other = m.archive_commit(str(work), state_of(m, work))
    clash, _ = m.push_archive(str(work), other, '20261221')
    assert clash.startswith(branch + '-') and git(origin, 'rev-parse', clash) == other


def test_push_reads_back_from_the_push_url(m, tmp_path):
    work, origin = repo(tmp_path)
    mirror = tmp_path / 'push-target.git'
    git(tmp_path, 'clone', '-q', '--bare', str(origin), str(mirror))
    git(work, 'remote', 'set-url', '--push', 'origin', str(mirror))
    (work / 'a.txt').write_text('edited\n')
    sha = m.archive_commit(str(work), state_of(m, work))
    branch, urls = m.push_archive(str(work), sha, '20261222')
    assert urls == [str(mirror)] and git(mirror, 'rev-parse', branch) == sha
    assert git(origin, 'for-each-ref', 'refs/heads/devcloud-archive') == ''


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
    m.remove(row, trees if trees is not None else {row['path']: kind}, saved or saved_of(m, path), evidence(m))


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


def test_a_tree_with_a_checked_out_submodule_is_kept_whole(m, tmp_path):
    """source-audit: an archive of the parent records the submodule only as a commit id."""
    work, _, main = with_main(tmp_path)
    sub = work / 'core'
    sub.mkdir()
    age(tmp_path)
    c = lambda p: m.canonical(str(p))
    rows = m.plan({c(work): 'clone', c(sub): 'submodule', c(main): 'clone'}, evidence(m), m.Paths([]), time.time())
    assert {r['path']: r['reason'] for r in rows}[c(work)] == 'contains another Git tree'
    assert c(sub) not in {r['path'] for r in rows}


def test_excluded_stores_are_not_discovered_but_the_bb_worktree_root_is(m, tmp_path, monkeypatch):
    bb = tmp_path / 'bb'
    worktrees = bb / 'plugins' / 'wt'
    for parent, name in ((bb / 'artifacts', 'a'), (worktrees, 'thr_x-1'), (tmp_path / 'backup-1', 'b'),
                         (tmp_path / 'home' / 'user', 'c'), (tmp_path / 'code', 'd')):
        repo(parent, name, remote=False)
    monkeypatch.setattr(m, 'SCAN_ROOTS', [str(tmp_path), str(worktrees)])
    monkeypatch.setattr(m, 'SKIP_PATHS', [str(bb), str(tmp_path / 'backup-*'), str(tmp_path / 'home' / '*')])
    assert set(m.discover()) == {m.canonical(str(worktrees / 'thr_x-1')), m.canonical(str(tmp_path / 'code' / 'd'))}


def test_tmp_entries_are_measured_for_the_report_and_never_planned(m, tmp_path, monkeypatch):
    tmp = tmp_path / 'tmp'
    for name in ('systemd-private-abc-x.service-1', 'tmux-0', '.X11-unix', 'plain', 'holder'):
        (tmp / name).mkdir(parents=True)
    (tmp / 'file.log').write_text('x' * 5000)
    (tmp / 'holder' / 'repo' / '.git').mkdir(parents=True)
    monkeypatch.setattr(m, 'TMP_ROOTS', [str(tmp)])
    items = m.tmp_items({m.canonical(str(tmp / 'holder' / 'repo')): 'clone'})
    assert sorted(os.path.basename(p) for p in items) == ['.X11-unix', 'file.log', 'plain',
                                                          'systemd-private-abc-x.service-1', 'tmux-0']
    report = m.tmp_report(items)
    assert report['items'] == 5 and report['top'][0]['path'].endswith('file.log')
    assert [r['path'] for r in report['list']] == [r['path'] for r in report['top']]
    assert (tmp / 'file.log').exists() and (tmp / 'plain').exists()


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
