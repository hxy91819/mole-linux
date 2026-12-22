"""Unit tests for devcloud_sweep.py, one or more per rule. The end-to-end run is in
test_devcloud_sweep_acceptance.py."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / '.claude/skills/devcloud-storage-upkeep/scripts/devcloud_sweep.py'
OLD = time.time() - 10 * 86400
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


def evidence(m, bound=None, threads=(), sources=None):
    bound = {m.canonical(p): r for p, r in (bound or {}).items()}
    return {'bound': m.Paths(bound, bound), 'threads': set(threads), 'sources': sources or {}}


def idle(m, path, ev=None, processes=None):
    return m.in_use(m.canonical(str(path)), ev or evidence(m), processes or m.Paths([]), OLD, time.time())


# --- in use 1: unarchived BB thread ----------------------------------------

def test_bound_environment_keeps_the_tree_inside_it_and_the_tree_holding_it(m, tmp_path):
    env = tmp_path / 'outer' / 'env'
    ev = evidence(m, {str(env): 'unarchived BB thread thr_a'})
    assert idle(m, env, ev) == 'unarchived BB thread thr_a'
    assert idle(m, env / 'sub', ev) == 'unarchived BB thread thr_a'
    assert idle(m, tmp_path / 'outer', ev) == 'unarchived BB thread thr_a'
    assert idle(m, tmp_path / 'outer' / 'env2', ev) is None


def test_bb_worktree_directory_follows_its_thread(m, tmp_path):
    path = tmp_path / 'worktrees' / 'thr_alive-2' / 'repo'
    assert idle(m, path, evidence(m, threads={'thr_alive'})) == 'unarchived BB thread thr_alive'
    assert idle(m, path, evidence(m, threads={'thr_other'})) is None


def fake_bb(m, monkeypatch, threads, count, environments=(), page=2):
    monkeypatch.setenv('BB_CLI', '/bin/true')
    monkeypatch.setattr(m, 'bb_command', lambda: ['bb'])
    monkeypatch.setattr(m, 'BB_PAGE', page)

    def bb_json(_bb, *args):
        if args[:2] == ('thread', 'count'):
            return {'total': count}
        if args[:2] == ('project', 'list'):
            return []
        rows = {'thread': threads, 'environment': list(environments)}[args[0]]
        offset, limit = int(args[args.index('--offset') + 1]), int(args[args.index('--limit') + 1])
        return rows[offset:offset + limit]
    monkeypatch.setattr(m, 'bb_json', bb_json)


def thread(i, env=None, archived=None):
    return {'id': f'thr_{i}', 'environmentId': env, 'archivedAt': archived, 'visibility': 'visible'}


def test_bb_threads_are_read_across_pages(m, monkeypatch, tmp_path):
    threads = [thread(i) for i in range(4)] + [thread(9, 'env_9')]
    fake_bb(m, monkeypatch, threads, 5, [{'id': 'env_9', 'path': str(tmp_path / 'e')}])
    ev = m.bb_evidence()
    assert ev['threads'] == {f'thr_{i}' for i in (0, 1, 2, 3, 9)}
    assert ev['bound'].holder(m.canonical(str(tmp_path / 'e'))) == 'unarchived BB thread thr_9'


def test_bb_thread_list_shorter_than_count_aborts(m, monkeypatch):
    fake_bb(m, monkeypatch, [thread(1)], 3)
    with pytest.raises(m.Abort, match='BB thread list incomplete'):
        m.bb_evidence()


def test_bb_environment_missing_for_unarchived_thread_aborts(m, monkeypatch):
    fake_bb(m, monkeypatch, [thread(1, 'env_gone')], 1)
    with pytest.raises(m.Abort, match='env_gone'):
        m.bb_evidence()


def test_bb_pages_repeating_records_abort(m, monkeypatch):
    fake_bb(m, monkeypatch, [thread(1), thread(1)], 2)
    with pytest.raises(m.Abort, match='repeated'):
        m.bb_evidence()


def test_bb_cli_failure_aborts(m, monkeypatch):
    monkeypatch.setattr(m, 'bb_command', lambda: ['/nonexistent/bb'])
    with pytest.raises(m.Abort, match='BB inventory unreadable'):
        m.bb_evidence()


# --- in use 2: processes ------------------------------------------------------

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


# --- in use 3: any change within 3 days -------------------------------------

def test_any_change_within_three_days_keeps_the_tree(m, tmp_path):
    work, _ = repo(tmp_path)
    (work / 'deep' / 'er').mkdir(parents=True)
    (work / 'deep' / 'er' / 'f').write_text('x')
    age(work)
    latest, size = m.activity(str(work), 'clone')
    assert time.time() - latest > m.IDLE and size > 0
    (work / 'deep' / 'er' / 'f').write_text('y')
    latest, _ = m.activity(str(work), 'clone')
    assert time.time() - latest < m.IDLE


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


# --- in use 4: BB project source --------------------------------------------

def test_project_source_keeps_the_tree_holding_it(m, tmp_path):
    ev = evidence(m, sources={m.canonical(str(tmp_path / 'proj' / 'app')): 'BB project source proj_x'})
    assert idle(m, tmp_path / 'proj', ev) == 'BB project source proj_x'
    assert idle(m, tmp_path / 'proj' / 'app', ev) == 'BB project source proj_x'
    assert idle(m, tmp_path / 'other', ev) is None


# --- idle Git trees -----------------------------------------------------------

def decide(m, path):
    path = m.canonical(str(path))
    return m.decide_git({'path': path}, m.git_state(path))


def test_merged_when_clean_without_local_commits(m, tmp_path):
    work, _ = repo(tmp_path)
    assert decide(m, work) == ('delete', 'merged: no local-only commits')


def test_merged_when_commits_reach_origin_through_other_pushes(m, tmp_path):
    work, origin = repo(tmp_path)
    git(work, 'commit', '-q', '--allow-empty', '-m', 'local')
    other = tmp_path / 'other'
    git(tmp_path, 'clone', '-q', str(origin), str(other))
    git(other, 'pull', '-q', '--ff-only', str(work), 'main')
    git(other, 'push', '-q', 'origin', 'main')
    assert decide(m, work) == ('delete', 'merged: reachable from origin branches')


def test_merged_when_patch_equivalent_to_origin_default(m, tmp_path):
    work, origin = repo(tmp_path)
    other = tmp_path / 'other'
    git(tmp_path, 'clone', '-q', str(origin), str(other))
    for tree, message in ((work, 'mine'), (other, 'theirs')):
        (tree / 'a.txt').write_text('a\nb\n')
        git(tree, 'commit', '-qam', message)
    git(other, 'push', '-q', 'origin', 'main')
    assert decide(m, work) == ('delete', 'merged: patch-equivalent to origin default branch')


@pytest.mark.parametrize('change, reason', [
    (lambda w: (w / 'a.txt').write_text('edit'), 'uncommitted changes'),
    (lambda w: (w / 'new.txt').write_text('new'), 'uncommitted changes'),
    (stash, 'uncommitted changes'),
    (lambda w: git(w, 'commit', '-q', '--allow-empty', '-m', 'local'), 'local commits not on origin'),
    (lambda w: git(w, 'branch', 'feature', git(w, 'commit-tree', 'HEAD^{tree}', '-p', 'HEAD', '-m', 'x')),
     'local commits not on origin'),
])
def test_unmerged_trees_with_origin_are_pushed(m, tmp_path, change, reason):
    work, _ = repo(tmp_path)
    change(work)
    assert decide(m, work) == ('push', reason)


def test_no_origin_is_deleted(m, tmp_path):
    work, _ = repo(tmp_path, remote=False)
    git(work, 'commit', '-q', '--allow-empty', '-m', 'local only')
    assert decide(m, work) == ('delete', 'no origin')


def test_unreadable_git_tree_is_deleted_as_no_origin(m, tmp_path):
    broken = tmp_path / 'broken'
    broken.mkdir()
    (broken / '.git').write_text('gitdir: /nonexistent/worktrees/x\n')
    assert decide(m, broken) == ('delete', 'no origin (Git cannot read this tree)')


@pytest.mark.parametrize('name', ['.env', '.env.local', 'server.pem', 'tls.key', 'credentials.json', 'id_ed25519'])
@pytest.mark.parametrize('remote', [True, False])
def test_changed_credential_file_is_neither_pushed_nor_deleted(m, tmp_path, name, remote):
    work, _ = repo(tmp_path, remote=remote)
    (work / name).write_text('secret')
    assert decide(m, work) == ('keep', 'credential-like file changed: ' + name)


def test_ignored_credential_file_also_keeps_the_tree(m, tmp_path):
    work, _ = repo(tmp_path)
    (work / '.gitignore').write_text('.env\n')
    git(work, 'add', '.gitignore')
    git(work, 'commit', '-qm', 'ignore')
    git(work, 'push', '-q', 'origin', 'main')
    (work / '.env').write_text('secret')
    assert decide(m, work) == ('keep', 'credential-like file changed: .env')


def test_archive_commit_holds_everything_and_is_repeatable(m, tmp_path):
    work, _ = repo(tmp_path)
    stashed = stash(work)
    (work / 'a.txt').write_text('edited\n')
    (work / 'untracked.txt').write_text('u\n')
    state = m.git_state(str(work))
    first, second = m.archive_commit(str(work), state), m.archive_commit(str(work), state)
    assert first == second
    assert git(work, 'show', first + ':a.txt') == 'edited'
    assert git(work, 'show', first + ':untracked.txt') == 'u'
    assert state['stashes'] == [stashed] and git(work, 'rev-parse', first + '^2') == stashed
    assert git(work, 'status', '--porcelain') == 'M a.txt\n?? untracked.txt'  # the tree itself is untouched


def test_push_reuses_a_branch_with_the_same_sha_and_avoids_name_clashes(m, tmp_path):
    work, origin = repo(tmp_path)
    (work / 'a.txt').write_text('edited\n')
    state = m.git_state(str(work))
    sha = m.archive_commit(str(work), state)
    branch = m.push_archive(str(work), state, sha, '20261221')
    assert branch == 'refs/heads/devcloud-archive/20261221/work'
    assert m.push_archive(str(work), state, sha, '20261221') == branch
    (work / 'a.txt').write_text('edited again\n')
    state = m.git_state(str(work))
    other = m.archive_commit(str(work), state)
    clash = m.push_archive(str(work), state, other, '20261221')
    assert clash.startswith(branch + '-') and git(origin, 'rev-parse', clash) == other


def test_linked_worktree_removal_goes_through_git(m, tmp_path):
    work, _ = repo(tmp_path)
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '--detach', str(linked))
    age(tmp_path)
    row = {'path': m.canonical(str(linked)), 'kind': 'linked'}
    m.remove(row, {row['path']: 'linked'}, time.time(), m.Paths([]))
    assert not linked.exists() and git(work, 'worktree', 'list').count('\n') == 0


def test_main_repository_with_registered_worktrees_stays(m, tmp_path):
    work, _ = repo(tmp_path)
    git(work, 'worktree', 'add', '-q', '--detach', str(tmp_path / 'linked'))
    age(tmp_path)
    assert decide(m, work) == ('keep', 'has linked worktrees')
    row = {'path': m.canonical(str(work)), 'kind': 'clone'}
    with pytest.raises(m.Keep, match='has linked worktrees'):
        m.remove(row, {}, time.time(), m.Paths([]))
    assert work.exists()


def test_recheck_before_delete_ignores_own_git_writes_but_not_new_files(m, tmp_path):
    work, _ = repo(tmp_path)
    age(work)
    git(work, 'update-ref', 'refs/remotes/origin/devcloud-archive/x', 'HEAD')  # what our push writes
    row = {'path': m.canonical(str(work)), 'kind': 'clone'}
    other, _ = repo(tmp_path, 'other')
    age(other)
    (other / 'late.txt').write_text('written after planning')
    with pytest.raises(m.Keep, match='modified within 3 days'):
        m.remove({'path': m.canonical(str(other)), 'kind': 'clone'}, {}, time.time(), m.Paths([]))
    m.remove(row, {}, time.time(), m.Paths([]))
    assert not work.exists() and other.exists()


# --- discovery and tmp ------------------------------------------------------

def test_discovery_finds_clones_and_linked_trees_but_not_tool_stores_or_submodules(m, tmp_path, monkeypatch):
    work, _ = repo(tmp_path)
    git(work, 'worktree', 'add', '-q', '--detach', str(tmp_path / 'linked'))
    repo(tmp_path / 'node_modules', 'pkg', remote=False)
    repo(tmp_path / 'store', 'cached', remote=False)
    sub = work / 'vendor' / 'lib'
    sub.mkdir(parents=True)
    (sub / '.git').write_text('gitdir: ../../.git/modules/lib\n')
    monkeypatch.setattr(m, 'SCAN_ROOTS', [str(tmp_path)])
    monkeypatch.setattr(m, 'SKIP_PATHS', [str(tmp_path / 'store')])
    found = m.discover()
    c = m.canonical
    assert found == {c(str(work)): 'clone', c(str(tmp_path / 'linked')): 'linked'}


def test_tmp_items_skip_session_entries_and_git_trees(m, tmp_path, monkeypatch):
    tmp = tmp_path / 'tmp'
    for name in ('systemd-private-abc-x.service-1', 'tmux-0', '.X11-unix', 'plain', 'holder'):
        (tmp / name).mkdir(parents=True)
    (tmp / 'file.log').write_text('x')
    (tmp / 'holder' / 'repo' / '.git').mkdir(parents=True)
    monkeypatch.setattr(m, 'TMP_ROOTS', [str(tmp)])
    items = m.tmp_items({m.canonical(str(tmp / 'holder' / 'repo')): 'clone'})
    assert sorted(os.path.basename(p) for p in items) == ['file.log', 'plain']


def test_tmp_items_follow_process_and_recent_rules(m, tmp_path):
    old, new, held = tmp_path / 'old', tmp_path / 'new', tmp_path / 'held'
    for d in (old, new, held):
        d.mkdir()
        (d / 'f').write_text('x')
    age(tmp_path)
    (new / 'f').write_text('y')
    c = m.canonical
    processes = m.Paths([c(str(held / 'f'))], {c(str(held / 'f')): 'process 1'})
    rows = {r['path']: r for r in m.plan({}, [c(str(p)) for p in (old, new, held)], evidence(m), processes, time.time())}
    assert rows[c(str(old))]['action'] == 'delete'
    assert rows[c(str(new))]['reason'] == 'in use: modified within 3 days'
    assert rows[c(str(held))]['reason'] == 'in use: process 1'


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
    work, _ = repo(tmp_path)
    git(work, 'worktree', 'add', '-q', '--detach', str(tmp_path / 'gone'))
    shutil.rmtree(tmp_path / 'gone')
    assert decide(m, work) == ('delete', 'merged: no local-only commits')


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


def test_excluded_stores_are_not_discovered_but_the_bb_worktree_root_is(m, tmp_path, monkeypatch):
    bb = tmp_path / 'bb'
    worktrees = bb / 'plugins' / 'wt'
    for parent, name in ((bb / 'artifacts', 'a'), (worktrees, 'thr_x-1'), (tmp_path / 'backup-1', 'b'),
                         (tmp_path / 'home' / 'user', 'c'), (tmp_path / 'code', 'd')):
        repo(parent, name, remote=False)
    monkeypatch.setattr(m, 'SCAN_ROOTS', [str(tmp_path), str(worktrees)])
    monkeypatch.setattr(m, 'SKIP_PATHS', [str(bb), str(tmp_path / 'backup-*'), str(tmp_path / 'home' / '*')])
    assert set(m.discover()) == {m.canonical(str(worktrees / 'thr_x-1')), m.canonical(str(tmp_path / 'code' / 'd'))}


def test_plan_reports_the_push_destination(m, tmp_path):
    work, origin = repo(tmp_path)
    (work / 'a.txt').write_text('edit')
    age(tmp_path)
    path = m.canonical(str(work))
    rows = m.plan({path: 'clone'}, [], evidence(m), m.Paths([]), time.time())
    assert rows[0]['action'] == 'push' and rows[0]['origin'] == str(origin)
    assert m.destinations(rows) == {'local:' + str(origin): {'items': 1, 'bytes': rows[0]['bytes']}}
