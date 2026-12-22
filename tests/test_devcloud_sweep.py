"""Unit tests for devcloud_sweep.py, one or more per rule. The end-to-end run is in
test_devcloud_sweep_acceptance.py."""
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


def evidence(m, bound=None, threads=None, sources=None):
    bound = {m.canonical(p): r for p, r in (bound or {}).items()}
    return {'bound': m.Paths(bound, bound), 'threads': threads or {}, 'sources': sources or {}, 'status': 'complete'}


def idle(m, path, ev=None, processes=None):
    return m.in_use(m.canonical(str(path)), ev or evidence(m), processes or m.Paths([]), OLD, time.time())


# --- in use: BB threads active within 14 days (auxiliary) -------------------

def fake_bb(m, monkeypatch, threads, count=None, environments=(), projects=(), page=2):
    monkeypatch.setattr(m, 'bb_command', lambda: ['bb'])
    monkeypatch.setattr(m, 'BB_PAGE', page)

    def bb_json(_bb, *args):
        if args[:2] == ('thread', 'count'):
            return {'total': sum(t['archivedAt'] is None for t in threads) if count is None else count}
        if args[:2] == ('project', 'list'):
            return list(projects)
        rows = {'thread': threads, 'environment': list(environments)}[args[0]]
        offset, limit = int(args[args.index('--offset') + 1]), int(args[args.index('--limit') + 1])
        return rows[offset:offset + limit]
    monkeypatch.setattr(m, 'bb_json', bb_json)


def thread(i, env=None, days=1, status='idle', archived=None):
    at = (time.time() - days * 86400) * 1000
    return {'id': f'thr_{i}', 'environmentId': env, 'archivedAt': archived, 'visibility': 'visible',
            'status': status, 'updatedAt': at, 'createdAt': at}


def test_thread_active_within_14_days_keeps_its_environment_and_worktree_directory(m, monkeypatch, tmp_path):
    threads = [thread('new', 'env_new', days=13), thread('old', 'env_old', days=15),
               thread('run', 'env_run', days=40, status='active'), thread('gone', 'env_gone', days=1, archived=1)]
    envs = [{'id': f'env_{n}', 'path': str(tmp_path / n)} for n in ('new', 'old', 'run', 'gone')]
    fake_bb(m, monkeypatch, threads, environments=envs)
    ev = m.bb_evidence(time.time())
    assert ev['status'] == 'complete'
    assert idle(m, tmp_path / 'new', ev).startswith('BB thread thr_new (last activity ')
    assert idle(m, tmp_path / 'run', ev) == 'BB thread thr_run (running)'
    assert idle(m, tmp_path / 'old', ev) is None and idle(m, tmp_path / 'gone', ev) is None
    assert idle(m, tmp_path / 'worktrees' / 'thr_new-2' / 'repo', ev).startswith('BB thread thr_new')
    assert idle(m, tmp_path / 'worktrees' / 'thr_old-1' / 'repo', ev) is None


def test_trees_nested_in_an_active_environment_are_judged_on_their_own(m, tmp_path):
    ev = evidence(m, {str(tmp_path / 'checkout'): 'BB thread thr_a (running)'})
    assert idle(m, tmp_path / 'checkout', ev) == 'BB thread thr_a (running)'
    assert idle(m, tmp_path, ev) == 'BB thread thr_a (running)'  # deleting it would delete the environment
    assert idle(m, tmp_path / 'checkout' / '.worktrees' / 'feature', ev) is None


def test_bb_threads_are_read_across_pages(m, monkeypatch, tmp_path):
    threads = [thread(i) for i in range(4)] + [thread(9, 'env_9')]
    fake_bb(m, monkeypatch, threads, environments=[{'id': 'env_9', 'path': str(tmp_path / 'e')}])
    ev = m.bb_evidence(time.time())
    assert set(ev['threads']) == {f'thr_{i}' for i in (0, 1, 2, 3, 9)}
    assert ev['bound'].holder(m.canonical(str(tmp_path / 'e'))).startswith('BB thread thr_9')


def test_partial_or_missing_bb_never_stops_the_round(m, monkeypatch):
    fake_bb(m, monkeypatch, [thread(1)], count=3)
    ev = m.bb_evidence(time.time())
    assert ev['status'].startswith('partial') and set(ev['threads']) == {'thr_1'}
    def broken(*_args):
        raise OSError('bb: connection refused')
    monkeypatch.setattr(m, 'bb_json', broken)
    ev = m.bb_evidence(time.time())
    assert ev['status'].startswith('unavailable') and not ev['threads'] and not ev['sources']


def test_host_without_bb_is_judged_on_files_and_processes_only(m, monkeypatch):
    monkeypatch.delenv('BB_CLI', raising=False)
    ev = m.bb_evidence(time.time())
    assert ev['status'] == 'unavailable: BB_CLI is not set' and not ev['threads']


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


def test_merged_when_clean_without_local_commits(m, tmp_path):
    work, _, main = with_main(tmp_path)
    (result, row) = decide(m, work, main)
    assert result == ('delete', 'merged: no local-only commits') and row['main'] == m.canonical(str(main))


def test_merged_when_commits_reach_origin_through_other_pushes(m, tmp_path):
    work, origin, main = with_main(tmp_path)
    git(work, 'commit', '-q', '--allow-empty', '-m', 'local')
    other = tmp_path / 'other'
    git(tmp_path, 'clone', '-q', str(origin), str(other))
    git(other, 'pull', '-q', '--ff-only', str(work), 'main')
    git(other, 'push', '-q', 'origin', 'main')
    assert decide(m, work, main)[0] == ('delete', 'merged: reachable from origin branches')


def test_merged_when_patch_equivalent_to_origin_default(m, tmp_path):
    work, origin, main = with_main(tmp_path)
    other = tmp_path / 'other'
    git(tmp_path, 'clone', '-q', str(origin), str(other))
    for tree, message in ((work, 'mine'), (other, 'theirs')):
        (tree / 'a.txt').write_text('a\nb\n')
        git(tree, 'commit', '-qam', message)
    git(other, 'push', '-q', 'origin', 'main')
    assert decide(m, work, main)[0] == ('delete', 'merged: patch-equivalent to origin default branch')


@pytest.mark.parametrize('change, reason', [
    (lambda w: (w / 'a.txt').write_text('edit'), 'uncommitted changes'),
    (lambda w: (w / 'new.txt').write_text('new'), 'uncommitted changes'),
    (stash, 'uncommitted changes'),
    (lambda w: git(w, 'commit', '-q', '--allow-empty', '-m', 'local'), 'local commits not on origin'),
    (lambda w: git(w, 'branch', 'feature', git(w, 'commit-tree', 'HEAD^{tree}', '-p', 'HEAD', '-m', 'x')),
     'local commits not on origin'),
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


def test_without_a_main_workspace_the_tree_is_reported(m, tmp_path):
    work, _ = repo(tmp_path, 'lonely', remote=False)
    (work / 'b.txt').write_text('own history\n')
    git(work, 'add', 'b.txt')
    git(work, 'commit', '-qm', 'own')
    assert decide(m, work)[0] == ('report', 'no main workspace found (same origin or shared root commit)')
    merged_clone, _ = repo(tmp_path, 'merged')
    assert decide(m, merged_clone)[0][0] == 'report'


def test_unreadable_git_tree_is_reported(m, tmp_path):
    broken = tmp_path / 'broken'
    broken.mkdir()
    (broken / '.git').write_text('gitdir: /nonexistent/worktrees/x\n')
    assert decide(m, broken)[0] == ('report', 'Git cannot read this tree (broken .git or main repository gone)')


def test_linked_worktree_main_is_its_main_repository(m, tmp_path):
    work, _ = repo(tmp_path)
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '-b', 'side', str(linked))
    (linked / 'x.txt').write_text('dirty')
    (result, row) = decide(m, linked)
    assert result == ('archive', 'uncommitted changes') and row['main'] == m.canonical(str(work))


# --- secrets ----------------------------------------------------------------

def test_secrets_are_new_modified_or_ignored_credential_files_but_not_deletions_or_templates(m, tmp_path):
    work, _, main = with_main(tmp_path)
    for name in ('tracked.pem', 'gone.key', '.env.example'):
        (work / name).write_text('committed')
    (work / '.gitignore').write_text('config/\n.env\n')
    git(work, 'add', '-A')
    git(work, 'commit', '-qm', 'files')
    (work / 'tracked.pem').write_text('rotated')            # modified tracked secret
    (work / 'gone.key').unlink()                             # deleted: nothing to keep
    (work / '.env.example').write_text('TOKEN=\nX=1\n')      # template
    (work / '.env').write_text('TOKEN=real')                 # ignored
    (work / 'config' / 'deep').mkdir(parents=True)
    (work / 'config' / 'deep' / 'credentials.json').write_text('{}')  # inside an ignored directory
    (work / 'id_ed25519').write_text('key')                  # untracked
    state = m.git_state(m.canonical(str(work)))
    assert state['secrets'] == ['.env', 'config/deep/credentials.json', 'id_ed25519', 'tracked.pem']
    assert 'gone.key' in state['changed'] and '.env.example' in state['changed']
    assert 'tracked.pem' not in state['changed']


def test_only_secrets_left_counts_as_merged(m, tmp_path):
    work, _, main = with_main(tmp_path)
    (work / '.env').write_text('TOKEN=x')
    (result, row) = decide(m, work, main)
    assert result == ('delete', 'merged: no local-only commits') and row['secrets'] == 1


def test_save_secrets_copies_with_0600_and_keeps_local_out_of_git(m, tmp_path):
    work, _, main = with_main(tmp_path)
    (work / 'sub').mkdir()
    (work / 'sub' / '.env').write_text('TOKEN=x')
    state = m.git_state(m.canonical(str(work)))
    row = {'path': m.canonical(str(work)), 'main': m.canonical(str(main))}
    target = m.save_secrets(row, state, '20261222')
    assert target == m.canonical(str(main / '.local' / 'devcloud-secrets' / '20261222' / 'work'))
    saved = Path(target) / 'sub' / '.env'
    assert saved.read_text() == 'TOKEN=x' and stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert (work / 'sub' / '.env').exists()  # copied; the tree itself is removed later
    assert git(main, 'status', '--porcelain') == ''  # .local is excluded from the main workspace
    assert m.save_secrets(row, state, '20261222').startswith(target + '-')  # a second copy never overwrites


def test_archive_commit_holds_everything_but_secrets_and_is_repeatable(m, tmp_path):
    work, _ = repo(tmp_path)
    (work / 'tracked.env').write_text('committed')
    (work / '.env').write_text('placeholder')
    git(work, 'add', '-A')
    git(work, 'commit', '-qm', 'env')
    stashed = stash(work)
    (work / 'a.txt').write_text('edited\n')
    (work / 'untracked.txt').write_text('u\n')
    (work / '.env').write_text('TOKEN=real')
    (work / 'new.pem').write_text('PRIVATE KEY')
    state = m.git_state(str(work))
    first, second = m.archive_commit(str(work), state), m.archive_commit(str(work), state)
    assert first == second
    assert git(work, 'show', first + ':a.txt') == 'edited'
    assert git(work, 'show', first + ':untracked.txt') == 'u'
    assert git(work, 'show', first + ':.env') == 'placeholder'  # the committed version, not the secret
    assert 'new.pem' not in git(work, 'ls-tree', '--name-only', first)
    assert state['stashes'] == [stashed] and git(work, 'rev-parse', first + '^2') == stashed
    assert git(work, 'status', '--porcelain') == 'M .env\n M a.txt\n?? new.pem\n?? untracked.txt'


# --- archive branches -------------------------------------------------------

def test_push_reuses_a_branch_with_the_same_sha_and_avoids_name_clashes(m, tmp_path):
    work, origin = repo(tmp_path)
    (work / 'a.txt').write_text('edited\n')
    state = m.git_state(str(work))
    sha = m.archive_commit(str(work), state)
    branch = m.push_archive(str(work), sha, '20261221')
    assert branch == 'refs/heads/devcloud-archive/20261221/work'
    assert m.push_archive(str(work), sha, '20261221') == branch
    (work / 'a.txt').write_text('edited again\n')
    other = m.archive_commit(str(work), m.git_state(str(work)))
    clash = m.push_archive(str(work), other, '20261221')
    assert clash.startswith(branch + '-') and git(origin, 'rev-parse', clash) == other


def test_local_archive_goes_into_the_main_workspace(m, tmp_path):
    work, _, main = with_main(tmp_path)
    (work / 'note.txt').write_text('only here')
    path = m.canonical(str(work))
    state = m.git_state(path)
    sha = m.archive_commit(path, state)
    row = {'path': path, 'kind': 'clone', 'main': m.canonical(str(main))}
    branch = m.local_archive(row, state, sha, '20261222')
    assert branch == 'refs/heads/devcloud-archive/20261222/work'
    assert git(main, 'show', branch + ':note.txt') == 'only here'


def test_local_archive_of_a_linked_tree_is_a_branch_of_its_repository(m, tmp_path):
    work, _ = repo(tmp_path)
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '--detach', str(linked))
    (linked / 'note.txt').write_text('only here')
    path = m.canonical(str(linked))
    state = m.git_state(path)
    sha = m.archive_commit(path, state)
    branch = m.local_archive({'path': path, 'kind': 'linked', 'main': state['main']}, state, sha, '20261222')
    assert git(work, 'show', branch + ':note.txt') == 'only here'


# --- removal ----------------------------------------------------------------

def test_dirty_linked_worktree_is_removed_through_git_after_saving(m, tmp_path):
    work, _ = repo(tmp_path)
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '--detach', str(linked))
    (linked / 'dirty.txt').write_text('saved elsewhere first')
    age(tmp_path)
    row = {'path': m.canonical(str(linked)), 'kind': 'linked'}
    m.remove(row, {row['path']: 'linked'}, time.time(), m.Paths([]))
    assert not linked.exists() and git(work, 'worktree', 'list').count('\n') == 0


def test_locked_linked_worktree_is_refused_by_git(m, tmp_path):
    work, _ = repo(tmp_path)
    linked = tmp_path / 'linked'
    git(work, 'worktree', 'add', '-q', '--detach', str(linked))
    git(work, 'worktree', 'lock', str(linked))
    age(tmp_path)
    row = {'path': m.canonical(str(linked)), 'kind': 'linked'}
    with pytest.raises(m.Keep, match='locked'):
        m.remove(row, {row['path']: 'linked'}, time.time(), m.Paths([]))
    assert linked.exists()


def test_main_repository_with_registered_worktrees_stays(m, tmp_path):
    work, _ = repo(tmp_path)
    git(work, 'worktree', 'add', '-q', '--detach', str(tmp_path / 'linked'))
    age(tmp_path)
    assert decide(m, work)[0] == ('keep', 'main workspace: has linked worktrees')
    row = {'path': m.canonical(str(work)), 'kind': 'clone'}
    with pytest.raises(m.Keep, match='has linked worktrees'):
        m.remove(row, {}, time.time(), m.Paths([]))
    assert work.exists()


def test_recheck_before_delete_ignores_own_git_writes_but_not_new_files(m, tmp_path):
    work, _ = repo(tmp_path)
    age(work)
    git(work, 'update-ref', 'refs/remotes/origin/devcloud-archive/x', 'HEAD')  # what our push writes
    other, _ = repo(tmp_path, 'other')
    age(other)
    (other / 'late.txt').write_text('written after planning')
    with pytest.raises(m.Keep, match='modified within 14 days'):
        m.remove({'path': m.canonical(str(other)), 'kind': 'clone'}, {}, time.time(), m.Paths([]))
    m.remove({'path': m.canonical(str(work)), 'kind': 'clone'}, {}, time.time(), m.Paths([]))
    assert not work.exists() and other.exists()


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
    c = m.canonical
    assert m.discover() == {c(str(work)): 'clone', c(str(tmp_path / 'linked')): 'linked'}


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
    assert sorted(os.path.basename(p) for p in items) == ['file.log', 'plain']
    report = m.tmp_report(items)
    assert report['items'] == 2 and report['top'][0]['path'].endswith('file.log')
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
    assert decide(m, work, main)[0] == ('delete', 'merged: no local-only commits')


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
