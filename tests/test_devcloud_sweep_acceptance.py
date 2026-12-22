"""End-to-end acceptance for devcloud_sweep.py: real Git repositories, real remotes,
a fake BB inventory and a real --execute run in a sandbox. Rerun after every change:

    python3 -m pytest -q tests/test_devcloud_sweep_acceptance.py
"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / '.claude/skills/devcloud-storage-upkeep/scripts/devcloud_sweep.py'
OLD = time.time() - 10 * 86400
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
    for d in (disk / 'code', tmp, state):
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

    def clone(name, origin=remote):
        target = disk / 'code' / name
        git(root, 'clone', '-q', str(origin), str(target))
        return target

    t = {name: clone(name) for name in ('project-main', 'thread-bound', 'busy', 'recent', 'merged-clean',
                                         'merged-reachable', 'merged-cherry', 'unmerged', 'secret',
                                         'secret-ignored', 'main-with-linked')}
    t['push-fails'] = clone('push-fails', hostile)
    t['no-origin'] = disk / 'code' / 'no-origin'
    git(root, 'init', '-q', str(t['no-origin']))
    commit(t['no-origin'], 'local.txt', 'only here\n', 'local')
    t['bb-worktree'] = disk / 'worktrees' / 'thr_alive-1' / 'repo'
    git(root, 'clone', '-q', str(remote), str(t['bb-worktree']))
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
    commit(t['push-fails'], 'b.txt', 'unpushed\n', 'unpushed')
    (t['secret'] / '.env').write_text('TOKEN=fixture\n')
    commit(t['secret-ignored'], '.gitignore', '.env\n', 'ignore env')
    (t['secret-ignored'] / '.env').write_text('TOKEN=fixture\n')
    t['linked'] = disk / 'code' / 'linked-locked'
    git(t['main-with-linked'], 'worktree', 'add', '-q', '-b', 'side', str(t['linked']))
    git(t['main-with-linked'], 'worktree', 'lock', str(t['linked']))
    (tmp / 'idle-dir').mkdir()
    (tmp / 'idle-dir/data.bin').write_bytes(b'x' * 4096)
    age(disk)
    age(tmp)
    (t['recent'] / 'a.txt').write_text('edited today\n')
    (tmp / 'fresh.log').write_text('written today\n')
    busy = subprocess.Popen(['sleep', '600'], cwd=t['busy'])

    threads = [{'id': 'thr_bound', 'environmentId': 'env_bound', 'archivedAt': None, 'visibility': 'visible'},
               {'id': 'thr_alive', 'environmentId': None, 'archivedAt': None, 'visibility': 'visible'},
               {'id': 'thr_done', 'environmentId': 'env_done', 'archivedAt': 1, 'visibility': 'visible'}]
    environments = [{'id': 'env_bound', 'path': str(t['thread-bound'])}, {'id': 'env_done', 'path': str(t['busy'])}]
    projects = [{'id': 'proj_x', 'sources': [{'path': str(t['project-main'])}]}]
    cli = bb_files(root, threads[:2], 2, environments, projects)
    m = load()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(m, 'SCAN_ROOTS', [str(disk)])
        patch.setattr(m, 'TMP_ROOTS', [str(tmp)])
        patch.setattr(m, 'SKIP_PATHS', [])
        patch.setenv('BB_CLI', str(cli))
        try:
            code = m.main(['--execute', '--state-dir', str(state)])
        finally:
            busy.kill()
            busy.wait()
    [report] = [json.loads(p.read_text()) for p in state.glob('devcloud-sweep-*.json')]
    rows = {row['path']: row for row in report['items']}
    yield dict(t, root=root, remote=remote, hostile=hostile, tmp=tmp, code=code, report=report,
               rows=rows, m=m, canonical=m.canonical, base=base)


def row(s, key):
    return s['rows'][s['canonical'](str(s[key]))]


def remote_branches(repo):
    out = subprocess.run(['git', 'for-each-ref', '--format=%(refname) %(objectname)', 'refs/heads/devcloud-archive'],
                         cwd=repo, capture_output=True, text=True, check=True).stdout
    return dict(line.split() for line in out.splitlines())


def test_round_completes(sandbox):
    assert sandbox['code'] == 0 and sandbox['report']['complete'], sandbox['report'].get('error')


@pytest.mark.parametrize('key, reason', [
    ('thread-bound', 'in use: unarchived BB thread thr_bound'),
    ('bb-worktree', 'in use: unarchived BB thread thr_alive'),
    ('busy', 'in use: process'),
    ('recent', 'in use: modified within 3 days'),
    ('project-main', 'in use: BB project source proj_x'),
    ('secret', 'credential-like file changed: .env'),
    ('secret-ignored', 'credential-like file changed: .env'),
    ('push-fails', 'push failed; retry next round'),
    ('linked', 'git refused: fatal: cannot remove a locked working tree'),
    ('main-with-linked', 'has linked worktrees'),
])
def test_kept_items_stay_with_their_reason(sandbox, key, reason):
    r = row(sandbox, key)
    assert sandbox[key].exists(), r
    assert r.get('result', r['action']) in ('keep', 'kept') and r['reason'].startswith(reason), r


@pytest.mark.parametrize('key, reason', [
    ('merged-clean', 'merged: no local-only commits'),
    ('merged-reachable', 'merged: reachable from origin branches'),
    ('merged-cherry', 'merged: patch-equivalent to origin default branch'),
    ('no-origin', 'no origin'),
])
def test_deleted_items_are_gone_without_a_pushed_branch(sandbox, key, reason):
    r = row(sandbox, key)
    assert not sandbox[key].exists() and r['result'] == 'removed' and r['reason'] == reason, r
    assert 'branch' not in r


def test_unmerged_tree_is_pushed_read_back_then_deleted(sandbox):
    r = row(sandbox, 'unmerged')
    assert r['result'] == 'removed' and not sandbox['unmerged'].exists(), r
    day = sandbox['report']['started'][:8]
    assert r['branch'] == f'refs/heads/devcloud-archive/{day}/unmerged'
    assert remote_branches(sandbox['remote'])[r['branch']] == r['sha']
    show = lambda spec: subprocess.run(['git', 'show', spec], cwd=sandbox['remote'], capture_output=True,
                                       text=True, check=True).stdout
    assert show(r['sha'] + ':a.txt') == 'uncommitted edit\n'
    assert show(r['sha'] + ':notes.txt') == 'untracked note\n'
    assert show(r['sha'] + ':feature.txt') == 'feature\n'
    parent = subprocess.run(['git', 'rev-parse', r['sha'] + '^1'], cwd=sandbox['remote'], capture_output=True,
                            text=True, check=True).stdout.strip()
    assert parent == sandbox['unmerged-sha']
    assert {p['branch'] for p in sandbox['report']['pushed']} == {r['branch']}


def test_push_failure_leaves_no_branch_and_keeps_the_tree(sandbox):
    assert not remote_branches(sandbox['hostile'])
    assert remote_branches(sandbox['remote']).keys() == {row(sandbox, 'unmerged')['branch']}


def test_tmp_items_follow_idle_and_recent(sandbox):
    idle, fresh = sandbox['tmp'] / 'idle-dir', sandbox['tmp'] / 'fresh.log'
    assert not idle.exists()
    assert sandbox['rows'][sandbox['canonical'](str(idle))]['result'] == 'removed'
    assert fresh.exists()
    assert sandbox['rows'][sandbox['canonical'](str(fresh))]['reason'] == 'in use: modified within 3 days'


def test_incomplete_bb_inventory_aborts_the_whole_round(tmp_path, monkeypatch):
    m = load()
    victim = tmp_path / 'disk' / 'merged'
    remote = tmp_path / 'remote.git'
    git(tmp_path, 'init', '-q', '--bare', str(remote))
    git(tmp_path, 'clone', '-q', str(remote), str(victim))
    commit(victim, 'a.txt', 'a\n', 'a')
    git(victim, 'push', '-q', 'origin', 'main')
    idle = tmp_path / 'tmp' / 'idle'
    idle.mkdir(parents=True)
    age(tmp_path)
    threads = [{'id': 'thr_a', 'environmentId': None, 'archivedAt': None, 'visibility': 'visible'}]
    cli = bb_files(tmp_path, threads, 5, [], [])  # count says 5, the list returns 1
    monkeypatch.setattr(m, 'SCAN_ROOTS', [str(tmp_path / 'disk')])
    monkeypatch.setattr(m, 'TMP_ROOTS', [str(tmp_path / 'tmp')])
    monkeypatch.setattr(m, 'SKIP_PATHS', [])
    monkeypatch.setenv('BB_CLI', str(cli))
    assert m.main(['--execute', '--state-dir', str(tmp_path / 'state')]) == 3
    [report] = [json.loads(p.read_text()) for p in (tmp_path / 'state').glob('devcloud-sweep-*.json')]
    assert not report['complete'] and 'BB thread list incomplete' in report['error']
    assert victim.exists() and idle.exists()
