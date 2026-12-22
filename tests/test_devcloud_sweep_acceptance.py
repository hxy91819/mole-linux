"""End-to-end acceptance for devcloud_sweep.py: real Git repositories, real remotes,
a fake BB inventory and a real --execute run in a sandbox. Rerun after every change:

    python3 -m pytest -q tests/test_devcloud_sweep_acceptance.py
"""
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / '.claude/skills/devcloud-storage-upkeep/scripts/devcloud_sweep.py'
OLD = time.time() - 20 * 86400
GIT = ['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.com', '-c', 'init.defaultBranch=main',
       '-c', 'protocol.file.allow=always', '-c', 'commit.gpgSign=false']

FAKE_BB = '''#!{python}
import json, sys
data = json.load(open({data!r}))
args = sys.argv[1:]
def option(name, default=0):
    return int(args[args.index(name) + 1]) if name in args else default
if args[:2] == ['thread', 'count']:
    print(json.dumps({{'total': data['count']}}))
elif args[1] == 'list':
    rows = {{'thread': data['threads'], 'environment': data['environments'], 'project': data['projects']}}[args[0]]
    if args[0] == 'project':
        print(json.dumps(rows))
    else:
        offset, limit = option('--offset'), option('--limit', 200)
        print(json.dumps(rows[offset:offset + limit]))
'''


def load():
    spec = importlib.util.spec_from_file_location('devcloud_sweep_acceptance', SCRIPT)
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


def commit(repo, name, text, message):
    (repo / name).write_text(text)
    git(repo, 'add', name)
    git(repo, 'commit', '-qm', message)
    return git(repo, 'rev-parse', 'HEAD')


def bb_files(root, threads, count, environments, projects):
    data = root / 'bb.json'
    data.write_text(json.dumps({'threads': threads, 'count': count, 'environments': environments, 'projects': projects}))
    cli = root / 'bb'
    cli.write_text(FAKE_BB.format(python=sys.executable, data=str(data)))
    cli.chmod(0o755)
    return cli


def ms(days):
    return (time.time() - days * 86400) * 1000


@pytest.fixture(scope='module', autouse=True)
def hermetic_git(tmp_path_factory):
    """No host Git config (global ignores, hooks, identities) leaks into the fixture or the sweep."""
    empty = tmp_path_factory.mktemp('gitconfig') / 'config'
    empty.write_text('')
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv('GIT_CONFIG_GLOBAL', str(empty))
        patch.setenv('GIT_CONFIG_NOSYSTEM', '1')
        yield


@pytest.fixture(scope='module')
def sandbox(tmp_path_factory):
    root = tmp_path_factory.mktemp('sweep')
    disk, tmp, state = root / 'disk', root / 'tmp', root / 'state'
    code, work = disk / 'code', disk / 'work'
    for d in (code, work, tmp, state):
        d.mkdir(parents=True)
    remote = root / 'remote.git'
    git(root, 'init', '-q', '--bare', str(remote))
    seed = root / 'seed'
    git(root, 'clone', '-q', str(remote), str(seed))
    base = commit(seed, 'a.txt', 'base\n', 'base')
    git(seed, 'push', '-q', 'origin', 'main')
    hostile = root / 'hostile.git'
    git(root, 'clone', '-q', '--bare', str(remote), str(hostile))
    hook = hostile / 'hooks/pre-receive'
    hook.write_text('#!/bin/sh\necho "remote is read-only" >&2\nexit 1\n')
    hook.chmod(0o755)

    t = {'main': code / 'main', 'project-main': disk / 'projects' / 'app'}
    git(root, 'clone', '-q', str(remote), str(t['main']))  # /data/code/<name>: a main workspace
    git(root, 'clone', '-q', str(remote), str(t['project-main']))  # a BB project source

    def clone(name, origin=remote):
        target = work / name
        git(root, 'clone', '-q', str(origin), str(target))
        return target

    for name in ('thread-bound', 'thread-idle', 'busy', 'recent', 'merged-clean', 'merged-reachable',
                 'merged-cherry', 'unmerged', 'secret', 'secret-ignored'):
        t[name] = clone(name)
    t['push-fails'] = clone('push-fails', hostile)
    t['no-origin'] = clone('no-origin')
    git(t['no-origin'], 'remote', 'remove', 'origin')
    t['no-origin-sha'] = commit(t['no-origin'], 'local.txt', 'only here\n', 'local')
    t['lonely'] = work / 'lonely'
    git(root, 'init', '-q', str(t['lonely']))
    commit(t['lonely'], 'own.txt', 'unrelated history\n', 'own')
    t['bb-worktree'] = disk / 'worktrees' / 'thr_alive-1' / 'repo'
    git(root, 'clone', '-q', str(remote), str(t['bb-worktree']))
    t['bb-worktree-idle'] = disk / 'worktrees' / 'thr_stale-1' / 'repo'
    git(root, 'clone', '-q', str(remote), str(t['bb-worktree-idle']))
    # Reachable: someone else pushed this tree's commit (and more); its tracking refs are stale.
    commit(t['merged-reachable'], 'r.txt', 'landed\n', 'landed elsewhere')
    git(seed, 'pull', '-q', '--ff-only', str(t['merged-reachable']), 'main')
    commit(seed, 'later.txt', 'later\n', 'later upstream work')
    git(seed, 'push', '-q', 'origin', 'main')
    # Patch-equivalent: upstream applied the same change as a different commit.
    commit(t['merged-cherry'], 'a.txt', 'base\nfix\n', 'fix (local)')
    commit(seed, 'a.txt', 'base\nfix\n', 'fix (applied upstream)')
    git(seed, 'push', '-q', 'origin', 'main')
    t['unmerged-sha'] = commit(t['unmerged'], 'feature.txt', 'feature\n', 'feature')
    (t['unmerged'] / 'a.txt').write_text('uncommitted edit\n')
    (t['unmerged'] / 'notes.txt').write_text('untracked note\n')
    (t['unmerged'] / '.env').write_text('TOKEN=fixture-unmerged\n')
    t['push-fails-sha'] = commit(t['push-fails'], 'b.txt', 'unpushed\n', 'unpushed')
    (t['secret'] / '.env').write_text('TOKEN=fixture\n')
    commit(t['secret-ignored'], '.gitignore', 'conf/\n', 'ignore conf')
    git(t['secret-ignored'], 'push', '-q', 'origin', 'HEAD:refs/heads/ignore-conf')
    (t['secret-ignored'] / 'conf').mkdir()
    (t['secret-ignored'] / 'conf' / 'server.key').write_text('KEY=fixture\n')
    (t['thread-idle'] / 'idle.txt').write_text('left by an idle thread\n')
    # Linked worktrees of the main workspace: a dirty one, a locked one, and an orphan.
    t['linked-dirty'] = work / 'linked-dirty'
    git(t['main'], 'worktree', 'add', '-q', '-b', 'side', str(t['linked-dirty']))
    (t['linked-dirty'] / 'wip.txt').write_text('work in progress\n')
    t['linked-locked'] = work / 'linked-locked'
    git(t['main'], 'worktree', 'add', '-q', '-b', 'locked', str(t['linked-locked']))
    git(t['main'], 'worktree', 'lock', str(t['linked-locked']))
    t['orphan'] = work / 'orphan'
    t['orphan'].mkdir()
    (t['orphan'] / '.git').write_text('gitdir: /nonexistent/repo/.git/worktrees/orphan\n')
    (t['orphan'] / 'file.txt').write_text('main repository is gone\n')
    (tmp / 'idle-dir').mkdir()
    (tmp / 'idle-dir/data.bin').write_bytes(b'x' * 4096)
    age(disk)
    age(tmp)
    (t['recent'] / 'a.txt').write_text('edited today\n')
    busy = subprocess.Popen(['sleep', '600'], cwd=t['busy'])

    threads = [{'id': 'thr_bound', 'environmentId': 'env_bound', 'archivedAt': None, 'visibility': 'visible',
                'status': 'idle', 'updatedAt': ms(2)},
               {'id': 'thr_idle', 'environmentId': 'env_idle', 'archivedAt': None, 'visibility': 'visible',
                'status': 'idle', 'updatedAt': ms(20)},
               {'id': 'thr_alive', 'environmentId': None, 'archivedAt': None, 'visibility': 'visible',
                'status': 'active', 'updatedAt': ms(30)},
               {'id': 'thr_stale', 'environmentId': None, 'archivedAt': None, 'visibility': 'visible',
                'status': 'idle', 'updatedAt': ms(30)}]
    environments = [{'id': 'env_bound', 'path': str(t['thread-bound'])}, {'id': 'env_idle', 'path': str(t['thread-idle'])}]
    projects = [{'id': 'proj_x', 'sources': [{'path': str(t['project-main'])}]}]
    cli = bb_files(root, threads, 4, environments, projects)
    m = load()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(m, 'SCAN_ROOTS', [str(disk)])
        patch.setattr(m, 'TMP_ROOTS', [str(tmp)])
        patch.setattr(m, 'SKIP_PATHS', [])
        patch.setattr(m, 'CODE_ROOT', m.canonical(str(code)))
        patch.setenv('BB_CLI', str(cli))
        try:
            code_ = m.main(['--execute', '--state-dir', str(state)])
        finally:
            busy.kill()
            busy.wait()
    [report] = [json.loads(p.read_text()) for p in state.glob('devcloud-sweep-*.json')]
    rows = {row['path']: row for row in report['items']}
    yield dict(t, root=root, remote=remote, hostile=hostile, tmp=tmp, code=code_, report=report,
               rows=rows, m=m, canonical=m.canonical, base=base, day=report['started'][:8])


def row(s, key):
    return s['rows'][s['canonical'](str(s[key]))]


def branches(repo, prefix='refs/heads/devcloud-archive'):
    out = subprocess.run(['git', 'for-each-ref', '--format=%(refname) %(objectname)', prefix],
                         cwd=repo, capture_output=True, text=True, check=True).stdout
    return dict(line.split() for line in out.splitlines())


def show(repo, spec):
    return subprocess.run(['git', 'show', spec], cwd=repo, capture_output=True, text=True, check=True).stdout


def test_round_completes_with_bb_as_one_source(sandbox):
    assert sandbox['code'] == 0 and sandbox['report']['complete'], sandbox['report'].get('error')
    assert sandbox['report']['bb'] == 'complete'


@pytest.mark.parametrize('key, reason', [
    ('thread-bound', 'in use: BB thread thr_bound (last activity '),
    ('bb-worktree', 'in use: BB thread thr_alive (running)'),
    ('busy', 'in use: process'),
    ('recent', 'in use: modified within 14 days'),
    ('main', 'main workspace: top-level repository of '),
    ('project-main', 'main workspace: BB project source proj_x'),
    ('linked-locked', 'git refused: fatal: cannot remove a locked working tree'),
    ('lonely', 'no main workspace found'),
    ('orphan', 'Git cannot read this tree'),
])
def test_kept_items_stay_with_their_reason(sandbox, key, reason):
    r = row(sandbox, key)
    assert sandbox[key].exists(), r
    assert r.get('result', r['action']) in ('keep', 'kept', 'report') and r['reason'].startswith(reason), r


def test_trees_without_a_main_workspace_are_listed_for_the_owner(sandbox):
    listed = {d['path'] for d in sandbox['report']['decide']}
    assert listed == {sandbox['canonical'](str(sandbox[k])) for k in ('lonely', 'orphan')}


@pytest.mark.parametrize('key, reason', [
    ('merged-clean', 'merged: no local-only commits'),
    ('merged-reachable', 'merged: reachable from origin branches'),
    ('merged-cherry', 'merged: patch-equivalent to origin default branch'),
    ('thread-idle', 'uncommitted changes'),
    ('bb-worktree-idle', 'merged: no local-only commits'),
])
def test_idle_trees_are_removed(sandbox, key, reason):
    r = row(sandbox, key)
    assert not sandbox[key].exists() and r['result'] == 'removed' and r['reason'] == reason, r


def test_unmerged_tree_is_pushed_read_back_then_deleted_and_its_secret_moved(sandbox):
    r = row(sandbox, 'unmerged')
    assert r['result'] == 'removed' and not sandbox['unmerged'].exists(), r
    assert r['branch'] == f'refs/heads/devcloud-archive/{sandbox["day"]}/unmerged'
    assert branches(sandbox['remote'])[r['branch']] == r['sha'] and r['stored'].startswith('origin ')
    assert show(sandbox['remote'], r['sha'] + ':a.txt') == 'uncommitted edit\n'
    assert show(sandbox['remote'], r['sha'] + ':notes.txt') == 'untracked note\n'
    assert show(sandbox['remote'], r['sha'] + ':feature.txt') == 'feature\n'
    assert '.env' not in show(sandbox['remote'], r['sha'] + ':')
    parent = git(sandbox['remote'], 'rev-parse', r['sha'] + '^1')
    assert parent == sandbox['unmerged-sha']
    saved = sandbox['main'] / '.local' / 'devcloud-secrets' / sandbox['day'] / 'unmerged' / '.env'
    assert saved.read_text() == 'TOKEN=fixture-unmerged\n' and stat.S_IMODE(saved.stat().st_mode) == 0o600


def test_push_failure_goes_to_a_local_branch_of_the_main_workspace(sandbox):
    r = row(sandbox, 'push-fails')
    assert r['result'] == 'removed' and not sandbox['push-fails'].exists(), r
    assert not branches(sandbox['hostile']) and 'remote is read-only' in r['push_error']
    assert r['stored'] == 'local ' + sandbox['canonical'](str(sandbox['main']))
    assert branches(sandbox['main'])[r['branch']] == r['sha']
    assert show(sandbox['main'], r['sha'] + ':b.txt') == 'unpushed\n'


def test_no_origin_goes_to_a_local_branch_of_the_main_workspace(sandbox):
    r = row(sandbox, 'no-origin')
    assert r['result'] == 'removed' and r['reason'] == 'no origin' and not sandbox['no-origin'].exists(), r
    assert branches(sandbox['main'])[r['branch']] == sandbox['no-origin-sha']


def test_merged_trees_move_their_secrets_before_deletion(sandbox):
    for key, rel in (('secret', '.env'), ('secret-ignored', 'conf/server.key')):
        r = row(sandbox, key)
        assert r['result'] == 'removed' and not sandbox[key].exists(), r
        saved = Path(r['secrets_saved']) / rel
        assert saved.exists() and stat.S_IMODE(saved.stat().st_mode) == 0o600
        assert 'branch' not in r
    assert git(sandbox['main'], 'status', '--porcelain', '--untracked-files=all') == ''  # .local stays out of Git


def test_dirty_linked_worktree_is_archived_then_removed_through_git(sandbox):
    r = row(sandbox, 'linked-dirty')
    assert r['result'] == 'removed' and not sandbox['linked-dirty'].exists(), r
    assert branches(sandbox['remote'])[r['branch']] == r['sha']
    assert show(sandbox['remote'], r['sha'] + ':wip.txt') == 'work in progress\n'
    assert 'linked-dirty' not in git(sandbox['main'], 'worktree', 'list')
    assert git(sandbox['main'], 'rev-parse', 'side')  # its own branch stays in the main repository


def test_only_branches_this_round_created_exist(sandbox):
    remote = set(branches(sandbox['remote']))
    assert remote == {row(sandbox, k)['branch'] for k in ('unmerged', 'linked-dirty', 'thread-idle')}
    local = set(branches(sandbox['main']))
    assert local == {row(sandbox, k)['branch'] for k in ('push-fails', 'no-origin')}


def test_tmp_entries_are_reported_not_deleted(sandbox):
    idle = sandbox['tmp'] / 'idle-dir'
    assert idle.exists()
    top = {entry['path'] for entry in sandbox['report']['tmp']['top']}
    assert sandbox['canonical'](str(idle)) in top
    assert all(r['kind'] != 'tmp' for r in sandbox['report']['items'])


def test_host_without_bb_still_runs_on_files_and_processes(tmp_path, monkeypatch):
    m = load()
    remote = tmp_path / 'remote.git'
    git(tmp_path, 'init', '-q', '--bare', str(remote))
    main = tmp_path / 'disk' / 'code' / 'main'
    git(tmp_path, 'clone', '-q', str(remote), str(main))
    commit(main, 'a.txt', 'a\n', 'a')
    git(main, 'push', '-q', 'origin', 'main')
    victim = tmp_path / 'disk' / 'work' / 'merged'
    git(tmp_path, 'clone', '-q', str(remote), str(victim))
    age(tmp_path)
    monkeypatch.delenv('BB_CLI', raising=False)
    monkeypatch.setattr(m, 'SCAN_ROOTS', [str(tmp_path / 'disk')])
    monkeypatch.setattr(m, 'TMP_ROOTS', [])
    monkeypatch.setattr(m, 'SKIP_PATHS', [])
    monkeypatch.setattr(m, 'CODE_ROOT', m.canonical(str(tmp_path / 'disk' / 'code')))
    assert m.main(['--execute', '--state-dir', str(tmp_path / 'state')]) == 0
    [report] = [json.loads(p.read_text()) for p in (tmp_path / 'state').glob('devcloud-sweep-*.json')]
    assert report['complete'] and report['bb'].startswith('unavailable')
    assert not victim.exists() and main.exists()
