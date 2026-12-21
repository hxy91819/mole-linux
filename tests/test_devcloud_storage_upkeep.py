"""Behavioral regressions for the devcloud-storage-upkeep worktree sweep.

Run: python3 -m pytest tests/test_devcloud_storage_upkeep.py -q
Builds throwaway repos with a local bare remote; never touches /data/code or a real remote.
"""

import argparse
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock
import pytest


SPEC = importlib.util.spec_from_file_location(
    'worktree_sweep',
    Path(__file__).resolve().parents[1] / '.claude/skills/devcloud-storage-upkeep/scripts/worktree_sweep.py')
assert SPEC and SPEC.loader
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)

_REAL_STORAGE_RUN = subprocess.run
_REAL_STORAGE_POPEN = subprocess.Popen
DOCKER_DF_STUB = '\n'.join(json.dumps({'Type': name, 'Size': '0B'}) for name in
    ('Images', 'Containers', 'Local Volumes', 'Build Cache'))

OLD = time.time() - 3 * 86400


def sh(*args, cwd=None):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class WorktreeSweepTests(unittest.TestCase):
    def setUp(self):
        example_site = Path(__file__).resolve().parents[1] / 'devcloud.example.gitconfig'
        self.enterContext(mock.patch.dict(os.environ, {'MOLE_DEVCLOUD_SITE': str(example_site)}))
        self.temp = tempfile.TemporaryDirectory(prefix='wt-sweep-test-', dir='/var/tmp')
        self.addCleanup(self.temp.cleanup)
        self.process_ids = []
        real_listdir = os.listdir

        def listdir(path):
            # A non-root runner cannot inspect unrelated system processes.
            # Only scan children started by this test.
            return self.process_ids if path == '/proc' else real_listdir(path)

        self.enterContext(mock.patch.object(m.os, 'listdir', side_effect=listdir))
        root = Path(self.temp.name)
        self.code, self.bare, self.state = root / 'code', root / 'remote.git', root / 'state'
        self.main = self.code / 'proj'
        self.code.mkdir()
        sh('git', 'init', '-q', '--bare', '-b', 'main', str(self.bare))
        sh('git', 'init', '-q', '-b', 'main', str(self.main))
        # core.excludesFile: keep the host's global ignores (which include .env) out of the test.
        for key, value in (('user.name', 'T'), ('user.email', 't@example.com'), ('core.excludesFile', '/dev/null')):
            sh('git', 'config', key, value, cwd=self.main)
        (self.main / '.gitignore').write_text('node_modules/\n')
        (self.main / 'a.txt').write_text('a\n')
        sh('git', 'add', '.', cwd=self.main)
        sh('git', 'commit', '-qm', 'init', cwd=self.main)
        sh('git', 'remote', 'add', 'origin', str(self.bare), cwd=self.main)
        sh('git', 'push', '-q', 'origin', 'main', cwd=self.main)
        sh('git', 'fetch', '-q', 'origin', cwd=self.main)
        sh('git', 'remote', 'set-head', 'origin', 'main', cwd=self.main)
        # Local remotes have no host; treat origin as the archive destination.
        patch = mock.patch.object(m.Repo, '_archive_destination', lambda _self, _logins: 'origin')
        patch.start()
        self.addCleanup(patch.stop)

    def add_process(self, cwd):
        proc = subprocess.Popen(['sleep', '60'], cwd=cwd)
        self.process_ids.append(str(proc.pid))
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)

    def add_worktree(self, name, *, commit=None, ignored=True):
        path = self.code / 'proj-worktrees' / name
        sh('git', 'worktree', 'add', '-q', '-b', name, str(path), 'main', cwd=self.main)
        if commit:
            (path / f'{name}.txt').write_text(commit)
            sh('git', 'add', '.', cwd=path)
            sh('git', 'commit', '-qm', commit, cwd=path)
        if ignored:
            (path / 'node_modules').mkdir()
            (path / 'node_modules' / 'dep.js').write_text('x')
        return path

    def age(self, path):
        gitdir = sh('git', 'rev-parse', '--path-format=absolute', '--git-dir', cwd=path)
        for target in (Path(gitdir) / 'HEAD', Path(gitdir) / 'index', Path(gitdir) / 'logs' / 'HEAD', path):
            if target.exists():
                os.utime(target, (OLD, OLD))

    def sweep(self, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = m.main(['--root', str(self.code), '--no-bb', '--state-dir', str(self.state), *extra])
        return rc, out.getvalue()

    def remote_refs(self):
        return sh('git', 'for-each-ref', '--format=%(refname) %(objectname)', cwd=self.bare)

    def test_dry_run_changes_nothing(self):
        merged = self.add_worktree('merged')
        self.age(merged)
        rc, out = self.sweep('--idle-hours', '1')
        self.assertEqual(rc, 0)
        self.assertIn('remove ×1', out)
        self.assertTrue(merged.exists())

    def test_merged_clean_worktree_is_removed_with_its_ignored_files(self):
        merged = self.add_worktree('merged')
        self.age(merged)
        rc, out = self.sweep('--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertFalse(merged.exists())
        self.assertTrue(self.main.exists())
        self.assertNotIn('archive/worktree', self.remote_refs())

    def test_merged_worktree_is_proven_without_a_local_origin_head(self):
        # Repos pushed after a local `git init` have no refs/remotes/origin/HEAD.
        merged = self.add_worktree('old-main')
        (self.main / 'later.txt').write_text('later')
        sh('git', 'add', '.', cwd=self.main)
        sh('git', 'commit', '-qm', 'later', cwd=self.main)
        sh('git', 'push', '-q', 'origin', 'main', cwd=self.main)
        sh('git', 'remote', 'set-head', 'origin', '-d', cwd=self.main)
        sh('git', 'update-ref', '-d', 'refs/remotes/origin/main', cwd=self.main)
        self.age(merged)
        rc, out = self.sweep('--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertFalse(merged.exists())
        self.assertNotIn('archive/worktree', self.remote_refs())

    def test_local_only_commit_is_pushed_to_archive_branch_before_removal(self):
        local = self.add_worktree('local', commit='only here')
        head = sh('git', 'rev-parse', 'HEAD', cwd=local)
        self.age(local)
        rc, out = self.sweep('--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertFalse(local.exists())
        self.assertRegex(self.remote_refs(), rf'refs/heads/archive/worktree/local-\S+ {head}')

    def test_uncommitted_changes_are_archived_as_a_wip_commit(self):
        dirty = self.add_worktree('dirty')
        (dirty / 'a.txt').write_text('edited\n')
        (dirty / 'new.txt').write_text('untracked\n')
        rc, out = self.sweep('--idle-hours', '0', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertFalse(dirty.exists())
        ref = [line.split()[0] for line in self.remote_refs().splitlines() if 'archive/worktree/dirty' in line][0]
        self.assertEqual(sh('git', 'show', f'{ref}:a.txt', cwd=self.bare), 'edited')
        self.assertEqual(sh('git', 'show', f'{ref}:new.txt', cwd=self.bare), 'untracked')
        self.assertNotIn('node_modules', sh('git', 'ls-tree', '-r', '--name-only', ref, cwd=self.bare))

    def test_secret_like_untracked_file_keeps_the_worktree(self):
        dirty = self.add_worktree('withenv')
        (dirty / '.env').write_text('TOKEN=x\n')
        rc, out = self.sweep('--idle-hours', '0', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertTrue(dirty.exists())
        self.assertIn('keep: archive would push risky files ×1', out)
        self.assertNotIn('archive/worktree', self.remote_refs())

    def test_worktree_used_by_a_process_is_kept(self):
        busy = self.add_worktree('busy')
        self.age(busy)
        self.add_process(busy)
        rc, out = self.sweep('--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertTrue(busy.exists())
        self.assertIn('keep: in use ×1', out)

    def test_internal_archive_commits_with_the_global_identity(self):
        # git.example.invalid rejects WIP commits whose committer is the repo-local GitHub identity.
        gitconfig = Path(self.temp.name) / 'global.gitconfig'
        gitconfig.write_text('[user]\n\tname = corp\n\temail = corp@corp.example\n')
        sh('git', 'config', 'user.email', 'personal@proton.example', cwd=self.main)
        for patch in (mock.patch.object(m, 'parse_remote', lambda _url: ('git.example.invalid', 'team')),
                      mock.patch.object(m, 'ENV', dict(m.ENV, GIT_CONFIG_GLOBAL=str(gitconfig)))):
            patch.start()
            self.addCleanup(patch.stop)
        dirty = self.add_worktree('identity')
        (dirty / 'a.txt').write_text('edited\n')
        rc, out = self.sweep('--idle-hours', '0', '--execute')
        self.assertEqual(rc, 0, out)
        ref = [line.split()[0] for line in self.remote_refs().splitlines() if 'archive/worktree/identity' in line][0]
        self.assertEqual(sh('git', 'log', '-1', '--format=%cn <%ce>', ref, cwd=self.bare), 'corp <corp@corp.example>')

    def test_same_named_worktrees_get_distinct_archive_branches(self):
        first = self.add_worktree('one', commit='first')
        second = self.code / 'other' / 'one'
        sh('git', 'worktree', 'add', '-q', '-b', 'one-b', str(second), 'main', cwd=self.main)
        (second / 'b.txt').write_text('b')
        sh('git', 'add', '.', cwd=second)
        sh('git', 'commit', '-qm', 'second', cwd=second)
        for path in (first, second):
            self.age(path)
        rc, out = self.sweep('--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertFalse(first.exists() or second.exists())
        self.assertEqual(self.remote_refs().count('refs/heads/archive/worktree/one-'), 2)

    def test_github_ssh_remotes_are_pushed_over_https(self):
        self.assertEqual(m.transport_url('git@github.com:hxy91819/bb.git'), 'https://github.com/hxy91819/bb.git')
        self.assertEqual(m.transport_url('ssh://git@github.com/o/r'), 'https://github.com/o/r.git')
        self.assertEqual(m.transport_url('git@git.example.invalid:wisp/mono2.git'), 'git@git.example.invalid:wisp/mono2.git')

    def test_committer_check_rejection_pushes_one_snapshot_and_keeps_exact_commits_locally(self):
        hook = self.bare / 'hooks' / 'pre-receive'
        hook.write_text('#!/bin/sh\nwhile read old new ref; do\n'
                        '  for c in $(git rev-list "$new" --not --all); do\n'
                        '    [ "$(git log -1 --format=%ce "$c")" = corp@corp.example ] || '
                        '{ echo "Rejected by committer-check" >&2; exit 1; }\n'
                        '  done\ndone\n')
        hook.chmod(0o755)
        gitconfig = Path(self.temp.name) / 'global.gitconfig'
        gitconfig.write_text('[user]\n\tname = corp\n\temail = corp@corp.example\n')
        for patch in (mock.patch.object(m, 'parse_remote', lambda _url: ('git.example.invalid', 'team')),
                      mock.patch.object(m, 'ENV', dict(m.ENV, GIT_CONFIG_GLOBAL=str(gitconfig)))):
            patch.start()
            self.addCleanup(patch.stop)
        sh('git', 'config', 'user.email', 'personal@proton.example', cwd=self.main)
        local = self.add_worktree('personal', commit='made with the personal identity')
        head = sh('git', 'rev-parse', 'HEAD', cwd=local)
        self.age(local)
        rc, out = self.sweep('--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertFalse(local.exists())
        ref = [line.split()[0] for line in self.remote_refs().splitlines() if 'archive/worktree/personal' in line][0]
        self.assertEqual(sh('git', 'log', '-1', '--format=%ce', ref, cwd=self.bare), 'corp@corp.example')
        self.assertEqual(sh('git', 'rev-parse', f'{ref}^{{tree}}', cwd=self.bare),
                         sh('git', 'rev-parse', f'{head}^{{tree}}', cwd=self.main))
        self.assertEqual(sh('git', 'rev-parse', ref, cwd=self.main), head)

    def test_push_rejection_reason_survives_server_noise(self):
        stderr = ('remote: \nremote: Processing pre-receive: ref-rules: 1        \n'
                  'remote: \x1b[31m[push-check] commit message must start with a type\x1b[0m\n'
                  'remote: +-------+\nremote: | To create a merge request |\n'
                  ' ! [remote rejected] abc -> archive/worktree/x (pre-receive hook declined)\n')
        reason = m.failure_text(subprocess.CalledProcessError(1, ['git', 'push'], '', stderr))
        self.assertIn('commit message must start with a type', reason)
        self.assertIn('pre-receive hook declined', reason)
        self.assertNotIn('Processing pre-receive', reason)
        self.assertNotIn('\x1b', reason)

    def test_recent_activity_keeps_the_worktree(self):
        fresh = self.add_worktree('fresh')
        rc, out = self.sweep('--execute')
        self.assertEqual(rc, 0, out)
        self.assertTrue(fresh.exists())
        self.assertIn('keep: active within 24h ×1', out)


    def test_opencraft_app_is_a_personal_login(self):
        self.assertIn('opencraft-app', m.DEFAULT_LOGINS)

    def test_deleted_tracked_npmrc_does_not_block_archive(self):
        path = self.add_worktree('npmrc')
        (path / '.npmrc').write_text('registry=https://example.invalid\n')
        sh('git', 'add', '.npmrc', cwd=path)
        sh('git', 'commit', '-qm', 'track npmrc', cwd=path)
        (path / '.npmrc').unlink()
        self.age(path)
        rc, out = self.sweep('--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertFalse(path.exists(), out)
        self.assertIn('archive/worktree', self.remote_refs())

    def test_untracked_npmrc_still_blocks_archive(self):
        path = self.add_worktree('npmrcnew')
        (path / '.npmrc').write_text('registry=https://example.invalid\n')
        self.age(path)
        rc, out = self.sweep('--idle-hours', '0', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertTrue(path.exists(), out)
        self.assertIn('risky files', out)
        self.assertNotIn('archive/worktree', self.remote_refs())

    def test_recent_head_mtime_keeps_without_status(self):
        path = self.add_worktree('freshhead')
        self.age(path)
        gitdir = Path(sh('git', 'rev-parse', '--path-format=absolute', '--git-dir', cwd=path))
        now = time.time()
        os.utime(gitdir / 'HEAD', (now, now))

        def status_paths(_path):
            raise AssertionError('status should not run')

        with mock.patch.object(m, 'status_paths', side_effect=status_paths):
            rc, out = self.sweep('--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertTrue(path.exists(), out)
        self.assertIn('keep: active within 1h ×1', out)

    def test_time_budget_keeps_the_directory_and_records_the_reason(self):
        path = self.add_worktree('budget')
        self.age(path)
        real = m.time.time
        state = {'start': None}

        def fake():
            now = real()
            if state['start'] is None:
                state['start'] = now
                return now
            return state['start'] + 3600

        with mock.patch.object(m.time, 'time', side_effect=fake):
            rc, out = self.sweep('--idle-hours', '1', '--budget-minutes', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertTrue(path.exists(), out)
        self.assertIn('time budget reached', out)
        logged = list(Path(self.state).glob('worktree-sweep-*.jsonl'))
        self.assertTrue(logged)
        self.assertIn('"result": "kept"', logged[0].read_text())
        self.assertIn('time budget reached', logged[0].read_text())

    def _quiet(self, *extra):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = m.main(['--root', str(self.code), '--no-bb', '--state-dir', str(self.state), '--quiet', *extra])
        return rc, out.getvalue(), err.getvalue()

    def test_quiet_is_silent_when_nothing_is_removed(self):
        path = self.add_worktree('quiet')
        rc, out, err = self._quiet()
        self.assertEqual(rc, 0)
        self.assertEqual(out, '')
        self.assertEqual(err, '')
        self.assertTrue(path.exists())

    def test_quiet_reports_a_removal_and_the_log(self):
        path = self.add_worktree('qremove')
        self.age(path)
        rc, out, err = self._quiet('--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out + err)
        self.assertFalse(path.exists())
        self.assertIn('removed ×1', out)
        self.assertIn('log:', out)
        self.assertEqual(err, '')

    def _ignore(self, line):
        gitignore = self.main / '.gitignore'
        gitignore.write_text(gitignore.read_text() + line)
        sh('git', 'add', '.gitignore', cwd=self.main)
        sh('git', 'commit', '-qm', 'ignore', cwd=self.main)

    def test_ignored_env_missing_from_main_keeps_the_worktree(self):
        self._ignore('.env\n')
        path = self.add_worktree('withignored')
        (path / '.env').write_text('TOKEN=only-here\n')
        self.age(path)
        rc, out = self.sweep('--idle-hours', '1', '--execute', '--json')
        self.assertEqual(rc, 0, out)
        self.assertTrue(path.exists(), out)
        self.assertIn('ignored secret-like file not in main checkout: .env', out)
        self.assertNotIn('archive/worktree', self.remote_refs())

    def test_ignored_env_with_different_contents_keeps_the_worktree(self):
        self._ignore('.env\n')
        (self.main / '.env').write_text('TOKEN=main\n')
        path = self.add_worktree('diffenv')
        (path / '.env').write_text('TOKEN=other\n')
        self.age(path)
        rc, out = self.sweep('--idle-hours', '1', '--execute', '--json')
        self.assertEqual(rc, 0, out)
        self.assertTrue(path.exists(), out)
        self.assertIn('ignored secret-like file not in main checkout: .env', out)

    def test_ignored_env_identical_to_main_is_removed(self):
        self._ignore('.env\n')
        (self.main / '.env').write_text('TOKEN=same\n')
        path = self.add_worktree('sameenv')
        (path / '.env').write_text('TOKEN=same\n')
        self.age(path)
        rc, out = self.sweep('--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertFalse(path.exists(), out)

    def test_secret_inside_ignored_directory_not_in_main_keeps_the_worktree(self):
        self._ignore('secret-dir/\n')
        path = self.add_worktree('secretdir')
        directory = path / 'secret-dir'
        directory.mkdir()
        (directory / 'credentials.json').write_text('{"a": 1}\n')
        self.age(path)
        rc, out = self.sweep('--idle-hours', '1', '--execute', '--json')
        self.assertEqual(rc, 0, out)
        self.assertTrue(path.exists(), out)
        self.assertIn('ignored secret-like file not in main checkout: secret-dir/credentials.json', out)

    def test_secrets_inside_node_modules_or_venvs_do_not_block(self):
        self._ignore('venv/\n')
        path = self.add_worktree('deps')
        (path / 'node_modules' / '.npmrc').write_text('token=x\n')
        venv = path / 'venv'
        venv.mkdir()
        (venv / 'pyvenv.cfg').write_text('home = /usr\n')
        (venv / '.env').write_text('TOKEN=venv\n')
        self.age(path)
        rc, out = self.sweep('--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertFalse(path.exists(), out)

    def test_process_scan_permission_error_keeps_all_candidates(self):
        path = self.add_worktree('scan')
        self.age(path)
        self.add_process(self.temp.name)
        real = os.readlink

        def readlink(target):
            if str(target).startswith('/proc/') and str(target).endswith('/cwd'):
                raise PermissionError(13, 'Permission denied', target)
            return real(target)

        with mock.patch.object(m.os, 'readlink', side_effect=readlink):
            rc, out = self.sweep('--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertTrue(path.exists(), out)
        self.assertIn('process scan incomplete', out)

    def test_process_maps_permission_error_keeps_all_candidates(self):
        path = self.add_worktree('maps')
        self.age(path)
        self.add_process(self.temp.name)
        real_open = open

        def fake_open(file, *args, **kwargs):
            if str(file).startswith('/proc/') and str(file).endswith('/maps'):
                raise PermissionError(13, 'Permission denied', file)
            return real_open(file, *args, **kwargs)

        with mock.patch('builtins.open', side_effect=fake_open):
            rc, out = self.sweep('--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertTrue(path.exists(), out)
        self.assertIn('process scan incomplete', out)

    def test_process_fd_permission_error_keeps_all_candidates(self):
        path = self.add_worktree('fds')
        self.age(path)
        self.add_process(self.temp.name)
        real = os.listdir

        def listdir(target):
            if str(target).startswith('/proc/') and str(target).endswith('/fd'):
                raise PermissionError(13, 'Permission denied', target)
            return real(target)

        with mock.patch.object(m.os, 'listdir', side_effect=listdir):
            rc, out = self.sweep('--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertTrue(path.exists(), out)
        self.assertIn('process scan incomplete', out)

    def test_missing_proc_entry_still_removes_an_idle_worktree(self):
        path = self.add_worktree('goneproc')
        self.age(path)
        self.add_process(self.temp.name)
        real = os.readlink

        def readlink(target):
            if str(target).startswith('/proc/') and str(target).endswith('/exe'):
                raise FileNotFoundError(2, 'No such file', target)
            return real(target)

        with mock.patch.object(m.os, 'readlink', side_effect=readlink):
            rc, out = self.sweep('--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertFalse(path.exists(), out)

    def _docker_failure(self, failing):
        path = self.add_worktree(failing)
        self.age(path)
        real_run, real_which = m.run, m.shutil.which

        def which(cmd):
            if cmd == 'docker':
                return '/usr/bin/docker'
            return real_which(cmd)

        def run(cmd, *args, **kwargs):
            check = kwargs.get('check', True)
            if cmd[:2] == ['docker', 'ps']:
                if failing == 'ps':
                    if check:
                        raise subprocess.CalledProcessError(1, cmd, '', 'down')
                    return subprocess.CompletedProcess(cmd, 1, '', 'down')
                return subprocess.CompletedProcess(cmd, 0, 'cid\n', '')
            if cmd[:2] == ['docker', 'inspect']:
                if check:
                    raise subprocess.CalledProcessError(1, cmd, '', 'down')
                return subprocess.CompletedProcess(cmd, 1, '', 'down')
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(m.shutil, 'which', side_effect=which), mock.patch.object(m, 'run', side_effect=run):
            rc, out = self.sweep('--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertTrue(path.exists(), out)
        self.assertIn('process scan incomplete', out)

    def test_docker_ps_failure_keeps_all_candidates(self):
        self._docker_failure('ps')

    def test_docker_inspect_failure_keeps_all_candidates(self):
        self._docker_failure('inspect')

    def test_unreachable_archive_destination_is_kept_without_push(self):
        local = self.add_worktree('gone-remote', commit='only here')
        self.age(local)
        sh('git', 'remote', 'set-url', 'origin', str(Path(self.temp.name) / 'missing.git'), cwd=self.main)
        rc, out = self.sweep('--idle-hours', '1', '--execute', '--json')
        self.assertEqual(rc, 0, out)
        self.assertTrue(local.exists(), out)
        self.assertIn('archive destination unreachable: origin', out)
        self.assertNotIn('archive/worktree', self.remote_refs())

    def test_push_rejection_still_fails_the_run(self):
        hook = self.bare / 'hooks' / 'pre-receive'
        hook.write_text('#!/bin/sh\necho rejected on purpose >&2\nexit 1\n')
        hook.chmod(0o755)
        local = self.add_worktree('rejected', commit='only here')
        self.age(local)
        rc, out = self.sweep('--idle-hours', '1', '--execute')
        self.assertEqual(rc, 1, out)
        self.assertTrue(local.exists(), out)
        self.assertIn('failed', out)

    def test_measure_reports_total_size_for_a_repo_with_only_kept_worktrees(self):
        kept = self.add_worktree('kept')
        (kept / 'blob.bin').write_bytes(b'\0' * (100 * 1024 * 1024))
        rc, out = self.sweep('--idle-hours', '1', '--measure')
        self.assertEqual(rc, 0, out)
        line = next(row for row in out.splitlines() if row.startswith('proj ['))
        seg = line.split('[', 1)[1].split(']', 1)[0]
        self.assertIn('GiB to free', seg)
        self.assertGreater(float(seg.split(' GiB, ', 1)[0]), 0.0, out)
        self.assertNotIn('unmeasured', seg)
        self.assertTrue(kept.exists(), out)

    def _install_fake_bb_and_git(self, state_file, *, fail_mode=''):
        bindir = Path(self.temp.name) / 'fake-bin'
        bindir.mkdir(exist_ok=True)
        real_git = shutil.which('git')
        assert real_git
        git_wrapper = bindir / 'git'
        git_wrapper.write_text(
            '#!/usr/bin/env python3\n'
            'import json, os, subprocess, sys\n'
            'log_path = os.environ.get("FAKE_GIT_LOG")\n'
            'if log_path:\n'
            '    with open(log_path, "a", encoding="utf-8") as fh:\n'
            '        fh.write(json.dumps(sys.argv[1:]) + "\\n")\n'
            f'os.execv("{real_git}", ["{real_git}"] + sys.argv[1:])\n'
        )
        git_wrapper.chmod(0o755)
        bb = bindir / 'bb'
        bb.write_text(
            '#!/usr/bin/env python3\n'
            'import json, os, sys\n'
            'state_path = os.environ["FAKE_BB_STATE"]\n'
            'fail_mode = os.environ.get("FAKE_BB_FAIL", "")\n'
            'with open(state_path, "r", encoding="utf-8") as fh:\n'
            '    state = json.load(fh)\n'
            'args = sys.argv[1:]\n'
            'state.setdefault("calls", []).append(args)\n'
            'with open(state_path, "w", encoding="utf-8") as fh:\n'
            '    json.dump(state, fh)\n'
            'if args[:3] == ["thread", "list", "--include-hidden"]:\n'
            '    print(json.dumps(state.get("threads", [])))\n'
            '    sys.exit(0)\n'
            'if args[:2] == ["environment", "list"]:\n'
            '    if fail_mode == "env_list":\n'
            '        sys.stderr.write("bb server unreachable\\n")\n'
            '        sys.exit(1)\n'
            '    print(json.dumps([e for e in state.get("environments", []) if e.get("status") != "destroyed"]))\n'
            '    sys.exit(0)\n'
            'if args[:2] == ["environment", "delete"]:\n'
            '    if fail_mode == "env_delete":\n'
            '        sys.stderr.write("bb rpc timeout\\n")\n'
            '        sys.exit(1)\n'
            '    env_id = args[2]\n'
            '    for env in state.get("environments", []):\n'
            '        if env["id"] == env_id:\n'
            '            if env.get("refuse"):\n'
            '                sys.stderr.write(env["refuse"] + "\\n")\n'
            '                sys.exit(1)\n'
            '            env["status"] = "destroyed"\n'
            '            with open(state_path, "w", encoding="utf-8") as fh:\n'
            '                json.dump(state, fh)\n'
            '            print(json.dumps({"ok": True}))\n'
            '            sys.exit(0)\n'
            '    sys.stderr.write("Environment not found\\n")\n'
            '    sys.exit(1)\n'
            'sys.stderr.write(f"unexpected bb command: {args}\\n")\n'
            'sys.exit(2)\n'
        )
        bb.chmod(0o755)
        env = dict(
            m.ENV,
            PATH=str(bindir) + os.pathsep + m.ENV.get('PATH', os.environ.get('PATH', '')),
            FAKE_BB_STATE=str(state_file),
            FAKE_BB_FAIL=fail_mode,
            FAKE_GIT_LOG=str(Path(self.temp.name) / 'fake-git-calls.jsonl'),
        )
        return env

    def _sweep_with_bb(self, env, *extra):
        out = io.StringIO()
        with mock.patch.object(m, 'ENV', env), contextlib.redirect_stdout(out):
            rc = m.main(['--root', str(self.code), '--state-dir', str(self.state), *extra])
        return rc, out.getvalue()

    def _jsonl_rows(self):
        logs = sorted(Path(self.state).glob('worktree-sweep-*.jsonl'))
        self.assertTrue(logs)
        return [json.loads(line) for line in logs[-1].read_text().splitlines() if line.strip()]

    def test_matching_bb_environment_is_deleted_with_recovery_command_after_worktree_removal(self):
        wt = self.add_worktree('bb-clean')
        head = sh('git', 'rev-parse', 'HEAD', cwd=wt)
        self.age(wt)
        state_file = Path(self.temp.name) / 'bb-state.json'
        state_file.write_text(json.dumps({
            'threads': [],
            'environments': [
                {'id': 'env_match', 'name': 'clean-env', 'path': str(wt), 'status': 'ready'},
                {'id': 'env_already', 'name': 'old-env', 'path': str(wt), 'status': 'destroyed'},
            ],
        }))
        env = self._install_fake_bb_and_git(state_file)
        rc, out = self._sweep_with_bb(env, '--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertFalse(wt.exists())
        saved = json.loads(state_file.read_text())
        by_id = {e['id']: e for e in saved['environments']}
        self.assertEqual(by_id['env_match']['status'], 'destroyed')
        delete_calls = [c for c in saved['calls'] if c[:2] == ['environment', 'delete']]
        self.assertEqual([c[2] for c in delete_calls], ['env_match'])
        git_calls = [
            json.loads(line)
            for line in Path(env['FAKE_GIT_LOG']).read_text().splitlines()
            if line.strip()
        ]
        self.assertTrue(any('worktree' in c and 'remove' in c and str(wt) in c for c in git_calls))
        rows = self._jsonl_rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row['result'], 'removed')
        self.assertIn('git fetch ', row.get('recovery_command', ''))
        self.assertIn(f'git worktree add ', row['recovery_command'])
        self.assertIn(str(wt), row['recovery_command'])
        self.assertIn(head, row['recovery_command'])
        self.assertEqual(row.get('bb_environments'), [{'id': 'env_match', 'action': 'delete', 'result': 'deleted'}])

    def test_non_exact_bb_environment_paths_are_untouched(self):
        wt = self.add_worktree('exact')
        self.age(wt)
        state_file = Path(self.temp.name) / 'bb-nonexact.json'
        state_file.write_text(json.dumps({
            'threads': [],
            'environments': [
                {'id': 'env_parent', 'name': 'parent', 'path': str(wt.parent), 'status': 'ready'},
                {'id': 'env_child', 'name': 'child', 'path': str(wt / 'sub'), 'status': 'ready'},
                {'id': 'env_sibling', 'name': 'sibling', 'path': str(wt) + '-2', 'status': 'ready'},
                {'id': 'env_main', 'name': 'main', 'path': str(self.main), 'status': 'ready'},
            ],
        }))
        env = self._install_fake_bb_and_git(state_file)
        rc, out = self._sweep_with_bb(env, '--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertFalse(wt.exists())
        saved = json.loads(state_file.read_text())
        self.assertEqual([c[2] for c in saved['calls'] if c[:2] == ['environment', 'delete']], ['env_child', 'env_sibling'])
        for item in saved['environments']:
            self.assertEqual(item['status'], 'destroyed' if item['id'] in ('env_child', 'env_sibling') else 'ready')
        row = self._jsonl_rows()[0]
        self.assertEqual(row.get('bb_environments'), [])
        self.assertIn('git worktree add ', row.get('recovery_command', ''))

    def test_refused_bb_environment_delete_is_logged_and_not_retried(self):
        wt = self.add_worktree('bb-refused', commit='local work')
        self.age(wt)
        state_file = Path(self.temp.name) / 'bb-refused.json'
        state_file.write_text(json.dumps({
            'threads': [],
            'environments': [
                {
                    'id': 'env_live',
                    'name': 'live-env',
                    'path': str(wt),
                    'status': 'ready',
                    'refuse': 'Environment still has live threads',
                },
            ],
        }))
        env = self._install_fake_bb_and_git(state_file)
        rc, out = self._sweep_with_bb(env, '--idle-hours', '1', '--execute')
        self.assertEqual(rc, 0, out)
        self.assertFalse(wt.exists())
        saved = json.loads(state_file.read_text())
        delete_calls = [c for c in saved['calls'] if c[:2] == ['environment', 'delete']]
        self.assertEqual(len(delete_calls), 1)
        self.assertEqual(saved['environments'][0]['status'], 'ready')
        row = self._jsonl_rows()[0]
        self.assertEqual(row['result'], 'removed')
        self.assertIn('refs/heads/archive/worktree/bb-refused-', row.get('recovery_command', ''))
        self.assertIn(row['recovery']['sha'], row['recovery_command'])
        envs = row.get('bb_environments') or []
        self.assertEqual(len(envs), 1)
        self.assertEqual(envs[0]['id'], 'env_live')
        self.assertEqual(envs[0]['result'], 'refused')
        self.assertIn('Environment still has live threads', envs[0].get('reason', ''))

    def test_bb_failure_does_not_block_worktree_deletion_and_logs_error(self):
        for fail_mode in ('env_list', 'env_delete', 'missing_binary'):
            with self.subTest(fail_mode=fail_mode):
                wt = self.add_worktree(f'bb-down-{fail_mode}')
                self.age(wt)
                state_file = Path(self.temp.name) / f'bb-down-{fail_mode}.json'
                state_file.write_text(json.dumps({
                    'threads': [],
                    'environments': [
                        {'id': 'env_down', 'name': 'down-env', 'path': str(wt), 'status': 'ready'},
                    ],
                }))
                env = self._install_fake_bb_and_git(state_file, fail_mode=fail_mode)
                if fail_mode == 'missing_binary':
                    orig_execute = m.execute_item
                    no_bb_path = os.pathsep.join(
                        p for p in os.environ.get('PATH', '').split(os.pathsep)
                        if not (Path(p) / 'bb').exists()
                    )

                    def remove_bb_during_execute(repo, item, stamp, bb_envs=None):
                        (Path(self.temp.name) / 'fake-bin' / 'bb').unlink(missing_ok=True)
                        env['PATH'] = str(Path(self.temp.name) / 'fake-bin') + os.pathsep + no_bb_path
                        return orig_execute(repo, item, stamp, bb_envs)

                    with mock.patch.object(m, 'execute_item', side_effect=remove_bb_during_execute):
                        rc, out = self._sweep_with_bb(env, '--idle-hours', '1', '--execute')
                else:
                    rc, out = self._sweep_with_bb(env, '--idle-hours', '1', '--execute')
                self.assertEqual(rc, 0, out)
                self.assertFalse(wt.exists())
                row = [r for r in self._jsonl_rows() if r.get('path') == str(wt)][0]
                self.assertEqual(row['result'], 'removed')
                self.assertIn('git worktree add ', row.get('recovery_command', ''))
                has_err = bool(row.get('bb_environment_error')) or any(
                    e.get('result') == 'failed' for e in (row.get('bb_environments') or [])
                )
                self.assertTrue(has_err, row)


def _load_docker_leftovers():
    spec = importlib.util.spec_from_file_location(
        'docker_leftovers',
        Path(__file__).resolve().parents[1] / '.claude/skills/devcloud-storage-upkeep/scripts/docker_leftovers.py')
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


leftovers = _load_docker_leftovers()


class DockerLeftoversTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='cache-caps-test-', dir='/var/tmp')
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.lock = root / 'docker-cleanup.lock'
        self.enterContext(mock.patch.object(leftovers, 'IMAGE_FIRST_SEEN', root / 'image-first-seen.json'))
        self.real_docker_producer = leftovers.docker_producer
        self.enterContext(mock.patch.object(leftovers, 'docker_producer', return_value=None))
        free_bytes = leftovers.free_bytes
        self.enterContext(mock.patch.object(leftovers, 'free_bytes', lambda: free_bytes(root)))
        self.lock.touch()
        self.retained = root / 'modes.json'
        self.retained.write_text('{"retained_volumes": []}\n')
        for name, value in (('DOCKER_LOCK_WAIT_SECONDS', 0), ('DOCKER_LOCK', str(self.lock)), ('RETAINED_VOLUMES_PATH', str(self.retained))):
            patch = mock.patch.object(leftovers, name, value, create=True)
            patch.start()
            self.addCleanup(patch.stop)
        which = mock.patch.object(leftovers.shutil, 'which', return_value=None)
        which.start()
        self.addCleanup(which.stop)

    def invoke(self, args, run=None, which=None):
        out, err = io.StringIO(), io.StringIO()
        patches = []
        if run is not None:
            patches.append(mock.patch.object(leftovers, 'run', side_effect=run))
        if which is not None:
            patches.append(mock.patch.object(leftovers.shutil, 'which', side_effect=which))
        for patch in patches:
            patch.start()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = leftovers.main(args)
        finally:
            for patch in patches:
                patch.stop()
        return rc, out.getvalue(), err.getvalue()

    def test_quiet_is_silent_when_nothing_is_configured(self):
        rc, out, err = self.invoke(['--quiet'])
        self.assertEqual(rc, 0)
        self.assertEqual(out, '')
        self.assertEqual(err, '')

    def _mount(self, name):
        mount = Path(self.temp.name) / name / '_data'
        mount.mkdir(parents=True)
        (mount / 'auto.cnf').write_text('x')
        return mount

    def _volume(self, name, mount):
        return {
            'Name': name,
            'Labels': {'com.docker.volume.anonymous': ''},
            'Mountpoint': str(mount),
            'Driver': 'local',
            'CreatedAt': '2020-01-01T00:00:00Z',
        }

    def test_docker_volume_ls_failure_does_not_delete_and_exits_1(self):
        commands = []

        def run(cmd, timeout=1800, check=False):
            commands.append(cmd)
            if cmd[:3] == ['docker', 'system', 'df']:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'Type': 'Build Cache', 'Size': '9GB'}), '')
            if cmd[:3] == ['docker', 'image', 'ls']:
                return subprocess.CompletedProcess(cmd, 0, '', '')
            if cmd == ['docker', 'builder', 'prune', '--help']:
                return subprocess.CompletedProcess(cmd, 0, '--max-used-space bytes', '')
            if cmd[:3] == ['docker', 'volume', 'ls']:
                return subprocess.CompletedProcess(cmd, 1, '', 'denied')
            if cmd[:2] == ['docker', 'image'] or cmd[:2] == ['docker', 'builder']:
                return subprocess.CompletedProcess(cmd, 0, stdout='Total reclaimed space: 0B\n', stderr='')
            raise AssertionError(cmd)

        rc, out, err = self.invoke(['--execute'], run=run, which=lambda name: '/usr/bin/docker' if name == 'docker' else None)
        self.assertEqual(rc, 1, out + err)
        self.assertIn('measure failed', out)
        self.assertFalse(any(cmd[:3] == ['docker', 'volume', 'rm'] for cmd in commands), commands)

    def test_retained_anonymous_volume_is_not_removed(self):
        kept = 'a' * 64
        other = 'b' * 64
        self.retained.write_text('{"retained_volumes": [{"name": "%s"}]}\n' % kept)
        mounts = {kept: self._mount('kept'), other: self._mount('other')}
        commands = []

        def run(cmd, timeout=1800, check=False):
            commands.append(cmd)
            if cmd[:3] == ['docker', 'system', 'df']:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'Type': 'Build Cache', 'Size': '9GB'}), '')
            if cmd[:3] == ['docker', 'image', 'ls']:
                return subprocess.CompletedProcess(cmd, 0, '', '')
            if cmd == ['docker', 'builder', 'prune', '--help']:
                return subprocess.CompletedProcess(cmd, 0, '--max-used-space bytes', '')
            if cmd[:3] == ['docker', 'volume', 'ls']:
                return subprocess.CompletedProcess(cmd, 0, stdout=kept + '\n' + other + '\n', stderr='')
            if cmd[:3] == ['docker', 'volume', 'inspect']:
                payload = [self._volume(item, mounts[item]) for item in (kept, other)]
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr='')
            if cmd[0] == 'du':
                return subprocess.CompletedProcess(cmd, 0, stdout='100\n', stderr='')
            if cmd[:3] == ['docker', 'volume', 'rm']:
                return subprocess.CompletedProcess(cmd, 0, stdout='\n'.join(cmd[3:]) + '\n', stderr='')
            if cmd[:2] == ['docker', 'image'] or cmd[:2] == ['docker', 'builder']:
                return subprocess.CompletedProcess(cmd, 0, stdout='Total reclaimed space: 0B\n', stderr='')
            raise AssertionError(cmd)

        rc, out, err = self.invoke(['--execute'], run=run, which=lambda name: '/usr/bin/docker' if name == 'docker' else None)
        self.assertEqual(rc, 0, out + err)
        removed = [cmd for cmd in commands if cmd[:3] == ['docker', 'volume', 'rm']]
        self.assertTrue(removed, commands)
        self.assertNotIn(kept, removed[0])
        self.assertIn(other, removed[0])

    def test_unreadable_retained_file_deletes_no_volumes(self):
        self.retained.write_text('{not json')
        name = 'c' * 64
        mount = self._mount('bad')
        commands = []

        def run(cmd, timeout=1800, check=False):
            commands.append(cmd)
            if cmd[:3] == ['docker', 'system', 'df']:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'Type': 'Build Cache', 'Size': '9GB'}), '')
            if cmd[:3] == ['docker', 'image', 'ls']:
                return subprocess.CompletedProcess(cmd, 0, '', '')
            if cmd == ['docker', 'builder', 'prune', '--help']:
                return subprocess.CompletedProcess(cmd, 0, '--max-used-space bytes', '')
            if cmd[:3] == ['docker', 'volume', 'ls']:
                return subprocess.CompletedProcess(cmd, 0, stdout=name + '\n', stderr='')
            if cmd[:3] == ['docker', 'volume', 'inspect']:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([self._volume(name, mount)]), stderr='')
            if cmd[0] == 'du':
                return subprocess.CompletedProcess(cmd, 0, stdout='100\n', stderr='')
            if cmd[:3] == ['docker', 'volume', 'rm']:
                raise AssertionError('volume removed')
            if cmd[:2] == ['docker', 'image'] or cmd[:2] == ['docker', 'builder']:
                return subprocess.CompletedProcess(cmd, 0, stdout='Total reclaimed space: 0B\n', stderr='')
            raise AssertionError(cmd)

        rc, out, err = self.invoke(['--execute'], run=run, which=lambda name: '/usr/bin/docker' if name == 'docker' else None)
        self.assertEqual(rc, 1, out + err)
        self.assertIn('retained volumes unreadable', out)
        self.assertFalse(any(cmd[:3] == ['docker', 'volume', 'rm'] for cmd in commands))

    def test_busy_docker_cleanup_lock_skips_docker(self):
        held = open(self.lock, 'a')
        self.addCleanup(held.close)
        import fcntl
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        commands = []

        def run(cmd, timeout=1800, check=False):
            commands.append(cmd)
            if cmd[:3] == ['docker', 'system', 'df']:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'Type': 'Build Cache', 'Size': '9GB'}), '')
            if cmd[:3] == ['docker', 'image', 'ls']:
                return subprocess.CompletedProcess(cmd, 0, '', '')
            if cmd == ['docker', 'builder', 'prune', '--help']:
                return subprocess.CompletedProcess(cmd, 0, '--max-used-space bytes', '')
            raise AssertionError(cmd)

        rc, out, err = self.invoke(
            ['--execute', '--quiet'], run=run, which=lambda name: '/usr/bin/docker' if name == 'docker' else None)
        self.assertEqual(rc, 0, out + err)
        self.assertIn('Docker cleanup lock busy', out)
        self.assertIn('cache prune not confirmed', out)
        self.assertEqual(err, '')
        self.assertEqual(commands, [])

    def test_fork_maintenance_lock_does_not_block_docker(self):
        fork_lock = Path(self.temp.name) / 'run.lock'
        with fork_lock.open('a') as held:
            leftovers.fcntl.flock(held, leftovers.fcntl.LOCK_EX | leftovers.fcntl.LOCK_NB)
            commands = []

            def run(cmd, **kwargs):
                commands.append(cmd)
                stdout = '--keep-storage' if '--help' in cmd else ''
                return subprocess.CompletedProcess(cmd, 0, stdout, '')

            rc, out, _ = self.invoke([], run=run, which=lambda _: '/usr/bin/docker')
        self.assertEqual(rc, 0, out)
        self.assertIn(['docker', 'image', 'ls', '-aq', '--no-trunc'], commands)

    def test_build_starting_after_discovery_stops_before_prune(self):
        commands = []

        def run(cmd, **kwargs):
            commands.append(cmd)
            stdout = '--keep-storage' if '--help' in cmd else ''
            return subprocess.CompletedProcess(cmd, 0, stdout, '')

        with mock.patch.object(leftovers, 'docker_producer', side_effect=[None, 42]):
            rc, out, _ = self.invoke(['--execute', '--quiet'], run=run, which=lambda _: '/usr/bin/docker')
        self.assertEqual(rc, 0, out)
        self.assertIn('Docker build/push active (PID 42)', out)
        self.assertFalse(any('prune' in cmd and '-f' in cmd for cmd in commands), commands)

    def test_push_or_unknown_process_listing_reports_blocked_cleanup(self):
        for probe, message, code in (
                (dict(return_value=42), 'Docker build/push active (PID 42)', 0),
                (dict(side_effect=PermissionError('proc denied')), 'activity unknown', 1)):
            with self.subTest(message=message), mock.patch.object(leftovers, 'docker_producer', **probe):
                rc, out, _ = self.invoke(['--execute', '--quiet'], run=mock.Mock(side_effect=AssertionError),
                                         which=lambda _: '/usr/bin/docker')
                self.assertEqual(rc, code, out)
                self.assertIn(message, out)
                self.assertIn('cache prune not confirmed', out)

    def test_process_probe_finds_build_and_push_clients(self):
        root = Path(self.temp.name)
        process = root / '42'
        process.mkdir()
        for argv, expect in (
                (b'/usr/bin/docker\0--context\0local\0buildx\0bake', 42),
                (b'docker\0image\0push\0app:tag', 42),
                (b'/usr/lib/docker/cli-plugins/docker-compose\0--file\0compose.yml\0build', 42),
                (b'buildctl\0--addr\0unix:///run/buildkit.sock\0build', 42),
                (b'docker\0container\0exec\0dev\0build', None),
                (b'dockerd\0--host=fd://', None),
                (b'docker\0builder\0prune', None)):
            with self.subTest(argv=argv):
                (process / 'cmdline').write_bytes(argv + b'\0')
                self.assertEqual(self.real_docker_producer(root), expect)

    def test_quiet_reports_a_real_prune_and_omits_zero_reclaim(self):
        commands = []

        def run(cmd, timeout=1800, check=False):
            commands.append(cmd)
            if cmd[:3] == ['docker', 'system', 'df']:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'Type': 'Build Cache', 'Size': '9GB'}), '')
            if cmd[:3] == ['docker', 'image', 'ls']:
                return subprocess.CompletedProcess(cmd, 0, '', '')
            if cmd == ['docker', 'builder', 'prune', '--help']:
                return subprocess.CompletedProcess(cmd, 0, '--max-used-space bytes', '')
            if cmd[:3] == ['docker', 'volume', 'ls']:
                return subprocess.CompletedProcess(cmd, 0, '', '')
            if cmd[:3] == ['docker', 'image', 'prune']:
                return subprocess.CompletedProcess(cmd, 0, stdout='Total reclaimed space: 0B\n', stderr='')
            if cmd[:3] == ['docker', 'builder', 'prune']:
                return subprocess.CompletedProcess(cmd, 0, stdout='Total reclaimed space: 2.5GB\n', stderr='')
            raise AssertionError(cmd)

        rc, out, err = self.invoke(
            ['--execute', '--quiet'], run=run, which=lambda name: '/usr/bin/docker' if name == 'docker' else None)
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn('0B', out)
        self.assertIn('docker BuildKit cache older than 72h: reclaimed 2.5GB rc=0', out)
        self.assertNotIn('dangling', out)
        self.assertEqual(err, '')


class TaggedImagePolicyTests(unittest.TestCase):
    setUp = DockerLeftoversTests.setUp
    invoke = DockerLeftoversTests.invoke

    def policy(self, *, referenced=False, latest=False, recent=False, labels=None,
               query_failure=False, final_reference=False, retag=False, protect_final=False,
               execute=True, help_text='--max-used-space bytes', rm_failure=False, old_buildkit=False,
               prune_failure=False, final_query_failure=False, fallback_failure=False,
               multiple=False, final_inspect_failure=False, images_override=None, quiet=False,
               cache_size="9GB", cache_error=False, older_witness=False, rm_keeps_tag=False,
               registry_tag_time=None, final_tag_time=None, registry_event=None, registry_journal=False):
        from datetime import datetime, timezone
        old = {'Id': 'sha256:old', 'RepoTags': ['registry:5000/team/app:v1.0.0'],
               'Created': '2020-01-01T00:00:00Z', 'Size': 1234, 'Config': {'Labels': labels or {}}}
        if registry_tag_time is not None:
            old['RepoDigests'] = ['registry:5000/team/app@sha256:old']
            old['Metadata'] = {'LastTagTime': registry_tag_time}
        newer = {'Id': 'sha256:new', 'RepoTags': ['registry:5000/team/app:v2.0.0'],
                 'Created': '2026-10-01T00:00:00Z', 'Size': 5678, 'Config': {'Labels': {}}}
        if recent:
            old['Created'] = datetime.now(timezone.utc).isoformat()
            newer['Created'] = '2099-01-01T00:00:00Z'
        middle = {'Id': 'sha256:middle', 'RepoTags': ['registry:5000/team/app:v1.1.0'],
                  'Created': '2021-01-01T00:00:00Z', 'Size': 2345, 'Config': {'Labels': {}}}
        images = [middle, old, newer] if multiple else ([old] if latest else [old, newer])
        if images_override is not None:
            images = images_override
        commands = []
        queries = 0
        image_lists = 0

        def run(cmd, timeout=1800, check=False):
            nonlocal queries, image_lists
            commands.append(cmd)
            data, rc = '', 0
            if cmd[:3] == ['docker', 'system', 'df']:
                return subprocess.CompletedProcess(cmd, int(cache_error), json.dumps({'Type': 'Build Cache', 'Size': cache_size}), 'measure denied' if cache_error else '')
            if cmd[:3] == ['docker', 'volume', 'ls']:
                pass
            elif cmd[:3] == ['docker', 'image', 'ls']:
                image_lists += 1
                if older_witness and image_lists > 1:
                    newer['Created'] = '2019-01-01T00:00:00Z'
                data = '\n'.join(i['Id'] for i in images)
            elif cmd[:3] == ['docker', 'image', 'inspect']:
                if final_inspect_failure and 'registry:5000/team/app:v1.0.0' in cmd:
                    return subprocess.CompletedProcess(cmd, 1, '', 'inspect denied')
                found = [dict(i) for i in images if i['Id'] in cmd[3:] or set(i['RepoTags']) & set(cmd[3:])]
                if 'registry:5000/team/app:v1.0.0' in cmd:
                    if retag:
                        found[0]['Id'] = 'sha256:replacement'
                    if final_tag_time:
                        found[0]['Metadata'] = {'LastTagTime': final_tag_time}
                    if protect_final:
                        found[0]['Config'] = {'Labels': {'mole.protect': 'true'}}
                data = json.dumps(found)
            elif cmd[0] == 'journalctl':
                data = '{}' if registry_journal else ''
            elif cmd[:2] == ['docker', 'events']:
                data = json.dumps(registry_event) if registry_event else ''
            elif cmd[:3] == ['docker', 'container', 'ls']:
                queries += 1
                rc = 1 if query_failure == 'ls' or (final_query_failure and queries > 1) else 0
                data = 'container' if referenced or query_failure == 'inspect' or (final_reference and queries > 1) else ''
            elif cmd[:3] == ['docker', 'container', 'inspect']:
                rc = 1 if query_failure == 'inspect' else 0
                data = json.dumps([{'Image': 'sha256:old'}])
            elif cmd[:3] == ['docker', 'image', 'rm']:
                rc = int(rm_failure)
                data = 'Untagged: ' + cmd[3]
                if not rc and not rm_keeps_tag:
                    for image in images:
                        image['RepoTags'] = [t for t in image['RepoTags'] if t != cmd[3]]
            elif cmd[:3] == ['docker', 'builder', 'prune'] and '--help' in cmd:
                data = help_text
            elif cmd[:3] in (['docker', 'builder', 'prune'], ['docker', 'image', 'prune']):
                data = 'Total reclaimed space: 0B'
                if fallback_failure and '--keep-storage' in cmd:
                    return subprocess.CompletedProcess(cmd, 1, '', 'fallback denied')
                if prune_failure:
                    return subprocess.CompletedProcess(cmd, 1, '', 'permission denied')
                if old_buildkit and '--max-used-space' in cmd:
                    return subprocess.CompletedProcess(cmd, 1, '', 'ERROR: buildkit v0.17.0+ is required for max-used-space and min-free-space filters')
            else:
                raise AssertionError(cmd)
            return subprocess.CompletedProcess(cmd, rc, data, 'denied' if rc else '')

        rc, out, err = self.invoke((['--execute'] if execute else []) + (['--quiet'] if quiet else []), run=run,
                                   which=lambda name: '/usr/bin/docker' if name == 'docker' else None)
        return rc, out, [c for c in commands if c[:3] == ['docker', 'image', 'rm']], commands

    def assert_kept(self, reason, **kwargs):
        rc, out, removed, _ = self.policy(**kwargs)
        self.assertEqual(removed, [], out)
        self.assertIn(reason, out)
        return rc

    def test_tagged_referenced_including_stopped_and_created_kept(self):
        self.assert_kept('container reference', referenced=True)

    def test_tagged_repository_latest_kept(self):
        self.assert_kept('latest batch', latest=True)

    def test_registry_version_keeps_recent_local_tag_and_docker_zero_time(self):
        for last_tag in ('2099-01-01T00:00:00Z', '0001-01-01T00:00:00Z'):
            with self.subTest(last_tag=last_tag):
                rc, out, removed, _ = self.policy(registry_tag_time=last_tag)
                self.assertEqual((rc, removed), (0, []), out)
                self.assertIn('keep: registry image', out)
                self.assertNotIn('eligible Docker images remain', out)

    def test_zero_tag_time_uses_first_seen_across_executions(self):
        zero = '0001-01-01T00:00:00Z'
        ledger = leftovers.IMAGE_FIRST_SEEN
        _, preview, removed, _ = self.policy(registry_tag_time=zero, execute=False)
        self.assertIn('registry image first seen within 24 hours', preview)
        self.assertFalse(ledger.exists())
        rc, out, removed, _ = self.policy(registry_tag_time=zero)
        self.assertEqual((rc, removed), (0, []), out)
        first = json.loads(ledger.read_bytes())
        self.assertIn('sha256:old', first)
        rc, out, removed, _ = self.policy(registry_tag_time=zero)
        self.assertEqual((rc, removed), (0, []), out)
        self.assertEqual(json.loads(ledger.read_bytes()), first)
        first['sha256:old'] -= 86401
        ledger.write_text(json.dumps(first))
        rc, out, removed, _ = self.policy(registry_tag_time=zero, final_reference=True)
        self.assertEqual((rc, removed), (0, []), out)
        self.assertIn('container reference', out)
        rc, out, removed, _ = self.policy(registry_tag_time=zero)
        self.assertEqual((rc, len(removed)), (0, 1), out)
        self.assertNotIn('sha256:old', leftovers.observe_images({'sha256:new'}, persist=True))

    def test_registry_version_rechecks_local_tag_after_selection(self):
        rc, out, removed, _ = self.policy(registry_tag_time='2020-01-01T00:00:00Z',
                                          final_tag_time='2099-01-01T00:00:00Z')
        self.assertEqual((rc, removed), (0, []), out)
        self.assertIn('registry image tagged within 24 hours', out)

    def test_registry_version_keeps_recent_use_with_no_remaining_container(self):
        pull = {'Type': 'image', 'Action': 'pull', 'Actor': {'ID': 'registry:5000/team/app:v1.0.0'}}
        for kwargs in ({'registry_event': pull}, {'registry_journal': True}):
            rc, out, removed, _ = self.policy(registry_tag_time='2020-01-01T00:00:00Z', **kwargs)
            self.assertEqual((rc, removed), (0, []), out)
            self.assertIn('within 24 hours', out)
        rc, out, removed, _ = self.policy(registry_tag_time='2020-01-01T00:00:00Z')
        self.assertEqual((rc, len(removed)), (0, 1), out)

    def test_tagged_under_24_hours_kept(self):
        self.assert_kept('not older than 24 hours', recent=True)

    def test_tagged_owner_protection_kept(self):
        for key in ('mole.protect', 'devcloud.protect'):
            with self.subTest(key=key):
                self.assert_kept('owner protection', labels={key: 'true'})

    def test_tagged_reference_query_failure_keeps_and_fails(self):
        for probe in ('ls', 'inspect'):
            with self.subTest(probe=probe):
                self.assertEqual(self.assert_kept('reference query failed', query_failure=probe), 1)

    def test_tagged_only_eligible_tag_removed_without_force(self):
        rc, out, removed, _ = self.policy()
        self.assertEqual(rc, 0, out)
        self.assertEqual(removed, [['docker', 'image', 'rm', 'registry:5000/team/app:v1.0.0']])
        self.assertTrue(all('-aq' in c for c in _ if c[:3] == ['docker', 'container', 'ls']))

    def test_tagged_final_reference_rechecked(self):
        self.assert_kept('container reference', final_reference=True)

    def test_tagged_final_tag_pointer_rechecked(self):
        self.assert_kept('tag changed', retag=True)

    def test_tagged_final_owner_label_rechecked(self):
        self.assert_kept('owner protection', protect_final=True)

    def test_tagged_dry_run_does_not_remove(self):
        rc, out, removed, commands = self.policy(execute=False)
        self.assertEqual(rc, 0, out)
        self.assertEqual(removed, [])
        self.assertFalse(any(c[:3] == ['docker', 'builder', 'prune'] and '--help' not in c for c in commands))

    def test_tagged_remove_failure_exits_1(self):
        self.assertEqual(self.policy(rm_failure=True)[0], 1)

    def test_post_cleanup_only_warns_for_still_eligible_old_tags(self):
        # This simulated daemon leaves inventory unchanged after a successful rm.
        rc, out, _, _ = self.policy(quiet=True, rm_keeps_tag=True)
        self.assertEqual(rc, 0, out)
        self.assertIn('eligible Docker images remain after cleanup: registry:5000/team/app:v1.0.0', out)
        rc, out, _, _ = self.policy(quiet=True, referenced=True)
        self.assertEqual(rc, 0, out)
        self.assertNotIn('eligible Docker images remain', out)

    def test_builder_cap_is_separate_from_age_prune(self):
        for flag in ('--max-used-space', '--keep-storage'):
            with self.subTest(flag=flag):
                rc, out, _, commands = self.policy(help_text=flag + ' bytes')
                self.assertEqual(rc, 0, out)
                prunes = [c for c in commands if c[:3] == ['docker', 'builder', 'prune'] and '--help' not in c]
                self.assertIn(['docker', 'builder', 'prune', '-f', flag, '10000000000'], prunes)
                self.assertIn(['docker', 'builder', 'prune', '-f', '--filter', 'until=72h'], prunes)

    def test_builder_old_server_uses_supported_keep_storage(self):
        rc, out, _, commands = self.policy(old_buildkit=True)
        self.assertEqual(rc, 0, out)
        self.assertIn(['docker', 'builder', 'prune', '-f', '--keep-storage', '10000000000'], commands)

    def test_builder_real_failure_does_not_fall_back_and_exits_1(self):
        rc, out, _, commands = self.policy(prune_failure=True)
        self.assertEqual(rc, 1, out)
        self.assertIn('permission denied', out)
        self.assertNotIn(['docker', 'builder', 'prune', '-f', '--keep-storage', '10000000000'], commands)

    def test_tagged_multiple_old_tags_use_newest_witness_in_any_order(self):
        rc, out, removed, _ = self.policy(multiple=True)
        self.assertEqual(rc, 0, out)
        self.assertEqual([c[3] for c in removed], ['registry:5000/team/app:v1.1.0', 'registry:5000/team/app:v1.0.0'])

    def test_tagged_final_image_query_failure_is_reported_per_tag(self):
        rc, out, removed, _ = self.policy(final_inspect_failure=True)
        self.assertEqual(rc, 1, out)
        self.assertEqual(removed, [])
        self.assertIn('keep: final image query failed', out)
        self.assertIn('keep: latest batch', out)

    def test_tagged_final_reference_query_failure_keeps_and_exits_1(self):
        self.assertEqual(self.assert_kept('reference query failed', final_query_failure=True), 1)

    def test_builder_fallback_failure_exits_1_and_reports_error(self):
        rc, out, _, commands = self.policy(old_buildkit=True, fallback_failure=True)
        self.assertEqual(rc, 1, out)
        self.assertIn('fallback denied', out)
        self.assertIn(['docker', 'builder', 'prune', '-f', '--keep-storage', '10000000000'], commands)

    def test_builder_unsupported_cap_exits_1(self):
        self.assertEqual(self.policy(help_text='unknown')[0], 1)


    def test_builder_prune_uses_decimal_byte_limit(self):
        rc, out, _, commands = self.policy(old_buildkit=True)
        self.assertEqual(rc, 0, out)
        caps = [c for c in commands if '--max-used-space' in c or '--keep-storage' in c]
        self.assertEqual([c[-1] for c in caps], ['10000000000', '10000000000'])

    def test_successful_cache_prune_needs_no_second_measurement(self):
        rc, out, _, commands = self.policy(latest=True, quiet=True, cache_error=True)
        self.assertEqual((rc, out), (0, ''))
        self.assertFalse(any(cmd[:3] == ['docker', 'system', 'df'] for cmd in commands))

    def test_short_lock_contention_waits_then_runs(self):
        import fcntl
        held = open(self.lock, 'a')
        self.addCleanup(held.close)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with mock.patch.object(leftovers, 'DOCKER_LOCK_WAIT_SECONDS', 120, create=True), \
                mock.patch.object(leftovers.time, 'sleep', side_effect=lambda _: held.close()):
            rc, out, _, commands = self.policy(latest=True, quiet=True)
        self.assertEqual(rc, 0, out)
        self.assertTrue(any(c[:3] == ['docker', 'builder', 'prune'] and '--help' not in c for c in commands))

    def test_commit_batches_keep_all_latest_variants_and_fixed_aliases(self):
        def image(tag, created, name):
            return {'Id': 'sha256:' + name, 'RepoTags': ['batch/app:' + tag],
                    'Created': created, 'Size': 100, 'Config': {'Labels': {}}}
        images = [image('hands-aaaaaaa', '2026-11-01T00:00:00Z', 'a1'),
                  image('brain-aaaaaaa', '2026-11-02T00:00:00Z', 'a2'),
                  image('hands-bbbbbbb', '2026-11-26T00:00:00Z', 'b1'),
                  image('brain-bbbbbbb', '2026-10-01T00:00:00Z', 'b2'),
                  image('latest', '2020-01-01T00:00:00Z', 'fixed1'),
                  image('local', '2020-01-01T00:00:00Z', 'fixed2')]
        rc, out, removed, _ = self.policy(images_override=images)
        self.assertEqual(rc, 0, out)
        self.assertEqual({c[3] for c in removed}, {'batch/app:hands-aaaaaaa', 'batch/app:brain-aaaaaaa'})
        self.assertIn('latest batch', out)
        self.assertIn('fixed tag', out)

    def test_old_commit_over_24_hours_is_removed_before_30_days(self):
        from datetime import datetime, timezone, timedelta
        now = datetime.now(timezone.utc)
        images = [{'Id': 'sha256:' + name, 'RepoTags': ['batch/app:' + tag],
                   'Created': (now - timedelta(hours=hours)).isoformat(), 'Size': 100,
                   'Config': {'Labels': {}}}
                  for name, tag, hours in [('old', 'abcdef1', 25), ('new', 'abcdef2', 1)]]
        rc, out, removed, _ = self.policy(images_override=images)
        self.assertEqual(rc, 0, out)
        self.assertEqual([c[3] for c in removed], ['batch/app:abcdef1'])


    def test_latest_batch_is_recomputed_before_each_removal(self):
        rc, out, removed, _ = self.policy(older_witness=True)
        self.assertEqual(rc, 0, out)
        self.assertEqual(removed, [])
        self.assertIn('latest batch', out)


def _load_go_cache_trim():
    spec = importlib.util.spec_from_file_location(
        'go_cache_trim',
        Path(__file__).resolve().parents[1] / '.claude/skills/devcloud-storage-upkeep/scripts/go_cache_trim.py')
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


trim = _load_go_cache_trim()
README_LINE = 'This directory holds cached build artifacts from the Go build system.\n'


@pytest.mark.parametrize('case', ['preview', 'orphan', 'server', 'workspace'])
def test_bazel_cache_trim(tmp_path, monkeypatch, case):
    root = tmp_path / 'custom-user-root'
    base = root / 'output'
    (base / 'readonly').mkdir(parents=True)
    (base / 'readonly').chmod(0o500)
    (root / 'cache').mkdir()
    (root / 'install').mkdir()
    source = tmp_path / 'workspace'
    (base / 'DO_NOT_BUILD_HERE').write_text(str(source))
    if case == 'workspace':
        source.mkdir()
    proc = tmp_path / 'proc'
    process = proc / '123'
    (process / 'fd').mkdir(parents=True)
    cmdline = b'java\0--output_base=' + os.fsencode(base) if case == 'server' else b'worker\0--persistent_worker'
    (process / 'cmdline').write_bytes(cmdline)
    (process / 'stat').write_text('123 (cmd) S 1 ' + '0 ' * 18)
    (process / 'maps').touch()
    (process / 'cwd').symlink_to(base)
    (process / 'exe').symlink_to('/bin/java' if case == 'server' else '/bin/worker')
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    probe = trim.bazel_processes
    monkeypatch.setattr(trim, 'bazel_processes', lambda base: probe(base, proc))
    stopped = []
    def stop(workers):
        stopped.extend(workers)
        (process / 'stat').unlink()
    monkeypatch.setattr(trim, 'stop_bazel_workers', stop)
    args = argparse.Namespace(execute=case != 'preview', bazel_output_user_root=[str(root)])
    assert trim.trim_bazel(args) == (1 if case == 'server' else 0)
    assert base.exists() == (case != 'orphan')
    assert [pid for pid, _ in stopped] == ([123] if case == 'orphan' else [])
    assert (root / 'cache').is_dir() and (root / 'install').is_dir()


class GoCacheTrimTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='go-cache-trim-', dir='/var/tmp')
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        bazel_patch = mock.patch.object(trim, 'bazel_candidates', return_value=[])
        bazel_patch.start(); self.addCleanup(bazel_patch.stop)
        self.cache = root / 'gocache'
        self.cache.mkdir()
        lint_patch = mock.patch.object(trim, 'lint_cache_directory', lambda: str(root / 'absent-lint'), create=True)
        lint_patch.start(); self.addCleanup(lint_patch.stop)
        (self.cache / 'README').write_text(README_LINE + 'Do not delete.\n')
        bindir = root / 'bin'
        bindir.mkdir()
        go = bindir / 'go'
        go.write_text('#!/bin/sh\nif [ "$1" = env ] && [ "$2" = GOCACHE ]; then\n'
                      '  printf "%s\\n" "$GO_CACHE_TRIM_DIR"\n  exit 0\nfi\nexit 1\n')
        go.chmod(0o755)
        self._env = mock.patch.dict(os.environ, {
            'PATH': str(bindir) + os.pathsep + os.environ.get('PATH', ''),
            'GO_CACHE_TRIM_DIR': str(self.cache),
        })
        self._env.start()
        self.addCleanup(self._env.stop)

    def entry(self, bucket, suffix, age_hours, body=b'payload'):
        directory = self.cache / f'{bucket:02x}'
        directory.mkdir(exist_ok=True)
        path = directory / (('ab' * 32) + '-' + suffix)
        path.write_bytes(body)
        when = time.time() - age_hours * 3600
        os.utime(path, (when, when))
        return path

    def run_trim(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = trim.main(list(args))
        return rc, out.getvalue(), err.getvalue()

    def test_old_go_cache_entries_are_deleted(self):
        old_a = self.entry(1, 'a', 25, b'aaa')
        old_d = self.entry(2, 'd', 30, b'dddd')
        kept_root = self.cache / (('cd' * 32) + '-a')
        kept_root.write_bytes(b'root')
        os.utime(kept_root, (time.time() - 30 * 3600, time.time() - 30 * 3600))
        other = self.cache / 'not-a-bucket'
        other.mkdir()
        kept_other = other / (('ef' * 32) + '-a')
        kept_other.write_bytes(b'other')
        os.utime(kept_other, (time.time() - 30 * 3600, time.time() - 30 * 3600))
        rc, out, err = self.run_trim('--execute')
        self.assertEqual(rc, 0, out + err)
        self.assertFalse(old_a.exists())
        self.assertFalse(old_d.exists())
        self.assertEqual(kept_root.read_bytes(), b'root')
        self.assertEqual(kept_other.read_bytes(), b'other')
        self.assertIn('deleted 2', out)

    def test_recent_go_cache_entries_are_kept(self):
        recent = self.entry(3, 'a', 23, b'new')
        rc, out, err = self.run_trim('--execute')
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(recent.read_bytes(), b'new')

    def test_non_matching_go_cache_names_are_kept(self):
        directory = self.cache / '0a'
        directory.mkdir()
        when = time.time() - 30 * 3600
        kept = {}
        for name, body in (
            ('notes.txt', b'notes'),
            (('a' * 63) + '-a', b'short'),
            (('a' * 64) + '-b', b'wrong-suffix'),
            ('trim.txt', b'trim'),
            ('testexpire.txt', b'expire'),
        ):
            path = directory / name
            path.write_bytes(body)
            os.utime(path, (when, when))
            kept[path] = body
        fuzz = self.cache / 'fuzz'
        fuzz.mkdir()
        fuzz_file = fuzz / 'case'
        fuzz_file.write_bytes(b'fuzz')
        os.utime(fuzz_file, (when, when))
        kept[fuzz_file] = b'fuzz'
        rc, out, err = self.run_trim('--execute')
        self.assertEqual(rc, 0, out + err)
        for path, body in kept.items():
            self.assertEqual(path.read_bytes(), body, path)

    def test_go_cache_symlink_is_kept_and_target_is_untouched(self):
        target = Path(self.temp.name) / 'outside'
        target.write_bytes(b'target-bytes')
        directory = self.cache / '0b'
        directory.mkdir()
        link = directory / (('12' * 32) + '-a')
        link.symlink_to(target)
        when = time.time() - 30 * 3600
        os.utime(link, (when, when), follow_symlinks=False)
        rc, out, err = self.run_trim('--execute')
        self.assertEqual(rc, 0, out + err)
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_bytes(), b'target-bytes')

    def test_empty_lint_cache_waits_for_initialization(self):
        lint = self.cache.parent / 'golangci-lint'
        lint.mkdir()
        with mock.patch.object(trim, 'lint_cache_directory', return_value=str(lint)):
            rc, out, err = self.run_trim('--execute', '--quiet')
        self.assertEqual((rc, out, err), (0, '', ''))
        self.assertEqual(list(lint.iterdir()), [])

    def test_missing_go_cache_readme_deletes_nothing_and_exits_1(self):
        (self.cache / 'README').unlink()
        old = self.entry(4, 'a', 30, b'keep-me')
        rc, out, err = self.run_trim('--execute', '--quiet')
        self.assertEqual(rc, 1, out + err)
        self.assertEqual(old.read_bytes(), b'keep-me')
        self.assertTrue(out or err)

    def test_go_cache_dry_run_deletes_nothing(self):
        old = self.entry(5, 'd', 30, b'dry')
        rc, out, err = self.run_trim()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(old.read_bytes(), b'dry')

    def test_go_cache_quiet_is_silent_when_nothing_is_deleted(self):
        self.entry(6, 'a', 23, b'fresh')
        rc, out, err = self.run_trim('--execute', '--quiet')
        self.assertEqual(rc, 0)
        self.assertEqual(out, '')
        self.assertEqual(err, '')


if __name__ == '__main__':
    unittest.main()


# New owner 2026-11-14 maintenance surfaces. External services are fakes.


def load_upkeep(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parents[1] /
        '.claude/skills/devcloud-storage-upkeep/scripts' / (name + '.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def clone_case(tmp_path, monkeypatch):
    c = load_upkeep('tmp_clone_sweep')
    root = tmp_path / 'tmp'
    root.mkdir()
    repo = root / 'clone'
    (repo / '.git').mkdir(parents=True)
    (repo / 'a').write_text('source')
    state = tmp_path / 'state.json'
    state.write_text(json.dumps({'path': str(repo), 'sha': 'a' * 40}))
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    fake = bindir / 'git'
    fake.write_text(r"""#!/usr/bin/env python3
import fcntl, json, os, sys
p = os.environ['CLONE_STATE']
lock = open(p + '.lock', 'a'); fcntl.flock(lock, fcntl.LOCK_EX)
s = json.load(open(p)); a = sys.argv[3:]; path = sys.argv[2]
s.setdefault('calls', []).append(a); json.dump(s, open(p, 'w'))
h = s['sha']; cmd = a[0]
if s.get('fail') == cmd: sys.exit(1)
if cmd == 'rev-parse': print(str(path) + '/.git' if '--git-common-dir' in a or '--git-dir' in a else h)
elif cmd == 'remote':
    if len(a) == 1: print('origin')
    else: print(s.get('url', 'https://github.com/hxy91819/example.git'))
elif cmd == 'config': print('remote.origin.url ' + s.get('url', 'https://github.com/hxy91819/example.git'))
elif cmd == 'status': print(s.get('dirty', ''), end='')
elif cmd == 'stash': print(s.get('stash', ''), end='')
elif cmd == 'worktree': print('worktree ' + path + '\nHEAD ' + h + '\n' + s.get('extra_worktree', ''))
elif cmd == 'ls-files': print(s.get('ignored', ''), end='')
elif cmd == 'for-each-ref':
    print('refs/heads/main ' + h)
    if s.get('local_branch'): print('refs/heads/local ' + 'b' * 40)
    if s.get('tag'): print('refs/tags/local ' + 'c' * 40)
elif cmd == 'ls-remote':
    if s.get('offline'): sys.exit(1)
    if a[-1].startswith(('refs/heads/archive/', 'refs/tags/archive/')):
        print(s.get('pushed', 'WRONG') + '\t' + a[-1])
    else:
        if not s.get('unpublished'): print(h + '\trefs/heads/main')
        for ref, sha in s.get('archives', {}).items(): print(sha + '\t' + ref)
elif cmd == 'push':
    if s.get('reject'): sys.exit(1)
    s.setdefault('archives', {})[a[-1].split(':', 1)[1]] = a[-1].split(':')[0]; s['pushed'] = a[-1].split(':')[0]; json.dump(s, open(p, 'w'))
elif cmd in ('merge-base', 'cat-file', 'symbolic-ref'): sys.exit(1)
else: sys.exit(2)
""")
    fake.chmod(0o755)
    monkeypatch.setattr(c.ws, 'ENV', dict(c.ws.ENV, PATH=str(bindir) + ':' + os.environ['PATH'], CLONE_STATE=str(state)))
    for target in (repo / 'a', repo / '.git', repo): os.utime(target, (OLD, OLD))
    return c, repo, root, state


def execute_single_clone(c, item, roots, references, stamp):
    c.prepare_clone(item, roots, references, stamp)
    c.remove_prepared(item, roots, c.reference_index(roots, [item['path']]))


def clone_plan(case, **changes):
    c, repo, root, state = case
    s = json.loads(state.read_text()); s.update(changes); state.write_text(json.dumps(s))
    return c.plan_clone(str(repo), [str(root)], {}, {})


@pytest.mark.parametrize('change,reason', [
    ({'dirty': '?? local.txt\n'}, 'dirty'),
    ({'stash': 'stash@{0}'}, 'stash'),
    ({'extra_worktree': 'worktree /somewhere/linked\n'}, 'linked worktrees'),
    ({'ignored': '.env\0'}, 'ignored credential'),
    ({'offline': True, 'unpublished': True}, 'unreachable'),
    ({'unpublished': True, 'url': 'https://github.com/other/upstream.git'}, 'no personal or internal remote'),
    ({'fail': 'status'}, 'check failed'),
])
def test_tmp_clone_guards_fail_closed(clone_case, change, reason):
    row = clone_plan(clone_case, **change)
    assert row['action'] == 'keep'
    assert reason in row['reason']


@pytest.mark.parametrize('guard', ['process', 'unknown', 'container', 'bb', 'recent', 'nested', 'remote_reference', 'alternate_reference', 'symlink', 'outside'])
def test_tmp_clone_filesystem_and_usage_guards(clone_case, guard, tmp_path):
    c, repo, root, state = clone_case
    anchors, refs, error = {}, {}, None
    if guard in ('process', 'container', 'bb'): c.ws.add_anchor(anchors, str(repo / 'child'), guard)
    if guard == 'unknown': error = 'process scan incomplete'
    if guard == 'recent': os.utime(repo / 'a', None)
    if guard == 'nested': (repo / 'inner' / '.git').mkdir(parents=True)
    if guard.endswith('_reference'): refs[str(repo)] = guard
    if guard == 'symlink':
        link = root / 'alias'; link.symlink_to(repo, target_is_directory=True); repo = link
    if guard == 'outside': root = tmp_path / 'other'; root.mkdir()
    row = c.plan_clone(str(repo), [str(root)], anchors, refs, scan_error=error)
    assert row['action'] == 'keep', row
    expected = {
        'process': 'in use', 'container': 'in use', 'bb': 'in use',
        'unknown': 'process scan incomplete', 'recent': 'active within',
        'nested': 'nested .git', 'remote_reference': 'remote_reference',
        'alternate_reference': 'alternate_reference', 'symlink': 'symlink', 'outside': 'outside',
    }
    assert expected[guard] in row['reason']


def test_tmp_clone_all_refs_need_live_proof(clone_case):
    assert clone_plan(clone_case)['action'] == 'remove'
    for change in ({'local_branch': True}, {'tag': True}, {'unpublished': True}):
        row = clone_plan(clone_case, **change)
        assert row['action'] == 'archive+remove'
        assert row['archive_objects']


@pytest.mark.parametrize('failure', ['reject', 'wrong_proof', 'busy_again', 'unknown_again', 'changed_again', 'delete_error'])
def test_tmp_clone_sink_failure_keeps_clone(clone_case, monkeypatch, failure):
    c, repo, root, state = clone_case
    row = clone_plan(clone_case, unpublished=True, reject=failure == 'reject')
    row['bytes'] = 4096
    anchors = {}
    if failure == 'busy_again': c.ws.add_anchor(anchors, str(repo), 'process new')
    def usage():
        if failure == 'unknown_again': raise c.ws.ScanIncomplete('process scan incomplete')
        if failure == 'changed_again': os.utime(repo / 'a', None)
        return anchors
    monkeypatch.setattr(c, 'usage_anchors', usage)
    if failure == 'wrong_proof':
        original = c.ws.git
        def wrong(path, *args, **kw):
            if args[0] == 'ls-remote' and args[-1].startswith('refs/heads/archive/'):
                return subprocess.CompletedProcess([], 0, 'WRONG\t' + args[-1] + '\n', '')
            return original(path, *args, **kw)
        monkeypatch.setattr(c.ws, 'git', wrong)
    if failure == 'delete_error': monkeypatch.setattr(c.shutil, 'rmtree', mock.Mock(side_effect=PermissionError('denied')))
    expected = {'reject': 'push', 'wrong_proof': 'does not match', 'busy_again': 'in use', 'unknown_again': 'scan incomplete', 'changed_again': 'active within', 'delete_error': 'denied'}[failure]
    with pytest.raises(Exception, match=expected): execute_single_clone(c, row, [str(root)], {}, 'test')
    assert repo.exists()
    calls = json.loads(state.read_text()).get('calls', [])
    assert not any('--force' in call or '-f' in call for call in calls if call[0] == 'push')


def test_tmp_clone_archive_logs_exact_refs_and_unlinks_no_symlink_target(clone_case, monkeypatch, tmp_path):
    c, repo, root, state = clone_case
    outside = tmp_path / 'outside'; outside.mkdir(); (outside / 'keep').write_text('keep')
    (repo / 'link').symlink_to(outside, target_is_directory=True)
    os.utime(repo, (OLD, OLD)); os.utime(repo / 'link', (OLD, OLD), follow_symlinks=False)
    row = clone_plan(clone_case, local_branch=True, tag=True); row['bytes'] = 4096
    monkeypatch.setattr(c, 'usage_anchors', lambda: {})
    execute_single_clone(c, row, [str(root)], {}, 'test')
    assert not repo.exists() and (outside / 'keep').exists()
    assert row['result'] == 'removed'
    assert len(row['archives']) == 2
    assert row['head'] == 'a' * 40 and row['urls'] and row['bytes'] == 4096


def test_tmp_clone_mono2_never_archives_to_github(clone_case):
    c, repo, root, state = clone_case
    (repo / '.git' / 'config').write_text('mono2')
    row = clone_plan(clone_case, unpublished=True, url='https://github.com/hxy91819/mono2.git')
    assert row['action'] == 'keep' and 'mono2' in row['reason']


@pytest.fixture
def pnpm_case(tmp_path, monkeypatch):
    p = load_upkeep('pnpm_store_prune')
    monkeypatch.setattr(p.local, 'mounts', lambda: {str(tmp_path): 'ext4'})
    store = tmp_path / 'store' / 'v11'; store.mkdir(parents=True); (store / 'cached').write_bytes(b'x' * 8192)
    (store / 'files').mkdir(); (store / 'index.db').touch()
    bindir = tmp_path / 'bin'; bindir.mkdir()
    fake = bindir / 'pnpm'
    fake.write_text(r"""#!/usr/bin/env python3
import os, sys
from pathlib import Path
with open(os.environ['PNPM_CALLS'], 'a') as f: f.write(' '.join(sys.argv[1:]) + '\n')
if os.environ.get('PNPM_FAIL') == sys.argv[-1]: sys.exit(1)
a=sys.argv[1:]
if a == ['--version']: print('12.0.0'); sys.exit(0)
if '--store-dir' in a:
    i=a.index('--store-dir'); a=a[:i]+a[i+2:]
if a == ['store', 'path']: print(os.environ['PNPM_STORE'])
elif a == ['store', 'prune']: Path(os.environ['PNPM_STORE'], 'cached').unlink(missing_ok=True)
else: sys.exit(2)
""")
    fake.chmod(0o755)
    monkeypatch.setattr(p.ws, 'ENV', dict(p.ws.ENV, PATH=str(bindir) + ':' + os.environ['PATH'], PNPM_STORE=str(store), PNPM_CALLS=str(tmp_path / 'calls')))
    monkeypatch.setattr(p, 'package_process_state', lambda: (1, 'idle'))
    monkeypatch.setattr(p, 'installed_pnpm', lambda: [str(fake)] if p.ws.ENV['PATH'] != '/nonexistent' else [])
    monkeypatch.setattr(p, 'discovery_paths', lambda failures: [])
    monkeypatch.setattr(p.Path, 'home', classmethod(lambda cls: tmp_path / 'home'))
    (tmp_path / 'home').mkdir()
    return p, store, tmp_path


@pytest.mark.parametrize('state', [0, 2])
def test_pnpm_busy_or_unknown_skips_prune(pnpm_case, monkeypatch, state):
    p, store, root = pnpm_case
    monkeypatch.setattr(p, 'package_process_state', lambda: (state, 'busy or unknown'))
    assert p.main(['--execute', '--quiet', '--state-dir', str(root / 'log')]) == 0
    assert (store / 'cached').exists()
    row = json.loads(next((root / 'log').glob('pnpm*.jsonl')).read_text().splitlines()[-1])
    assert row['result'] == 'skipped' and row['reason'] == 'busy or unknown'
    assert 'store prune' not in (root / 'calls').read_text() if (root / 'calls').exists() else True


def test_pnpm_default_is_read_only_and_quiet(pnpm_case, capsys):
    p, store, root = pnpm_case
    assert p.main(['--quiet', '--state-dir', str(root / 'log')]) == 0
    assert (store / 'cached').exists() and not capsys.readouterr().out


def test_pnpm_executes_owner_command_and_records_sizes(pnpm_case):
    p, store, root = pnpm_case
    assert p.main(['--execute', '--state-dir', str(root / 'log')]) == 0
    assert not (store / 'cached').exists()
    row = json.loads(next((root / 'log').glob('pnpm*.jsonl')).read_text().splitlines()[-1])
    assert row['before_bytes'] > row['after_bytes'] and row['result'] == 'pruned'


@pytest.mark.parametrize('failure', ['path', 'prune', 'measure', 'missing'])
def test_pnpm_failures_are_reported(pnpm_case, monkeypatch, failure, capsys):
    p, store, root = pnpm_case
    if failure == 'measure': monkeypatch.setattr(p, 'store_bytes', lambda path: (_ for _ in ()).throw(RuntimeError('du failed')))
    elif failure == 'missing': monkeypatch.setitem(p.ws.ENV, 'PATH', '/nonexistent')
    else: monkeypatch.setitem(p.ws.ENV, 'PNPM_FAIL', failure)
    assert p.main(['--execute', '--quiet', '--state-dir', str(root / 'log')]) == 1
    assert capsys.readouterr().err


@pytest.mark.parametrize('args,busy', [(['node', '/usr/bin/pnpm.cjs', 'install'], True), (['npm', 'ci'], False), (['yarn'], False), (['pnpm', 'add', 'x'], True), (['pnpm', 'run', 'dev'], False), (['python', 'some-pnpm-install-test.py'], False)])
def test_package_process_classification(args, busy):
    p = load_upkeep('pnpm_store_prune')
    assert p.installing(args) is busy


def test_pnpm_proc_permission_is_unknown(tmp_path, monkeypatch):
    p = load_upkeep('pnpm_store_prune')
    with mock.patch.object(p.os, 'listdir', side_effect=PermissionError('denied')):
        assert p.package_process_state()[0] == 2


@pytest.mark.parametrize('execute', [False, True])
def test_worktree_missing_environments_swept_even_without_worktrees(tmp_path, execute):
    # Reuse the fake bb binary, not the real BB service.
    helper = WorktreeSweepTests('test_dry_run_changes_nothing'); helper.setUp()
    try:
        state = tmp_path / 'bb.json'
        state.write_text(json.dumps({'environments': [
            {'id': 'gone', 'path': str(tmp_path / 'gone'), 'status': 'ready'},
            {'id': 'refused', 'path': str(tmp_path / 'gone2'), 'status': 'ready', 'refuse': 'Environment still has live threads'},
            {'id': 'existing', 'path': str(helper.main), 'status': 'ready'},
            {'id': 'destroyed', 'path': str(tmp_path / 'old'), 'status': 'destroyed'}]}))
        env = helper._install_fake_bb_and_git(state)
        rc, out = helper._sweep_with_bb(env, *(['--execute'] if execute else []))
        assert rc == 0
        calls = [x for x in json.loads(state.read_text())['calls'] if x[:2] == ['environment', 'delete']]
        assert [x[2] for x in calls] == (['gone', 'refused'] if execute else [])
        if execute:
            rows = helper._jsonl_rows()
            assert any(x.get('bb_environments', [{}])[0].get('result') == 'refused' for x in rows)
    finally: helper.doCleanups()


def test_tmp_clone_reference_index_reads_remote_and_alternates(clone_case, monkeypatch):
    c, repo, root, state = clone_case
    other = root / 'other'
    (other / '.git' / 'objects' / 'info').mkdir(parents=True)
    original = c.ws.git
    def fake_config(path, *args, **kw):
        if args[0] == 'config':
            return subprocess.CompletedProcess([], 0, f'remote.origin.url file://{repo}\n', '')
        return original(path, *args, **kw)
    monkeypatch.setattr(c.ws, 'git', fake_config)
    assert 'remote URL reference' in c.reference_index([str(root)], [str(repo)])[str(repo)]
    def empty_config(path, *args, **kw):
        if args[0] == 'config': return subprocess.CompletedProcess([], 1, '', '')
        return original(path, *args, **kw)
    monkeypatch.setattr(c.ws, 'git', empty_config)
    (other / '.git' / 'objects' / 'info' / 'alternates').write_text(str(repo / '.git' / 'objects') + '\n')
    assert 'alternates reference' in c.reference_index([str(root)], [str(repo)])[str(repo)]


def test_tmp_clone_local_remote_aliases_and_tilde_are_resolved(clone_case, monkeypatch):
    c, repo, root, state = clone_case
    monkeypatch.setenv('HOME', str(root))
    assert c.local_path('~/clone', str(root / 'other')) == str(repo)


def test_tmp_clone_still_checks_usage_after_archive(clone_case, monkeypatch):
    c, repo, root, state = clone_case
    row = clone_plan(clone_case, unpublished=True)
    calls = []
    def usage():
        calls.append(1)
        anchors = {}
        if len(calls) > 1: c.ws.add_anchor(anchors, str(repo), 'process after push')
        return anchors
    monkeypatch.setattr(c, 'usage_anchors', usage)
    with pytest.raises(c.ws.Keep, match='in use'): execute_single_clone(c, row, [str(root)], {}, 'test')
    assert repo.exists() and row['archives']


@pytest.mark.parametrize('failure', ['status', 'stash', 'worktree', 'ls-files', 'for-each-ref', 'rev-parse'])
def test_tmp_clone_git_failure_never_deletes(clone_case, failure):
    assert clone_plan(clone_case, fail=failure)['action'] == 'keep'


def test_pnpm_rechecks_processes_after_sizing(pnpm_case, monkeypatch):
    p, store, root = pnpm_case
    monkeypatch.setattr(p, 'package_process_state', mock.Mock(side_effect=[(1, 'idle'), (0, 'new installer')]))
    assert p.main(['--execute', '--quiet', '--state-dir', str(root / 'log')]) == 0
    assert (store / 'cached').exists()
    assert 'store prune' not in (root / 'calls').read_text()


def test_pnpm_process_title_is_detected():
    p = load_upkeep('pnpm_store_prune')
    assert not p.installing(['npm install', '', ''])
    assert p.installing(['node', '--no-warnings', '/usr/bin/pnpm.cjs', 'install'])


def test_tmp_clone_real_git_preserves_unpublished_branch_and_annotated_tag(tmp_path, monkeypatch):
    c = load_upkeep('tmp_clone_sweep')
    root = tmp_path / 'clones'; root.mkdir()
    repo = root / 'repo'; remote = tmp_path / 'remote.git'
    sh('git', 'init', '-q', '--bare', '-b', 'main', str(remote))
    sh('git', 'init', '-q', '-b', 'main', str(repo))
    sh('git', 'config', 'user.name', 'T', cwd=repo)
    sh('git', 'config', 'user.email', 't@example.com', cwd=repo)
    sh('git', 'config', 'core.excludesFile', '/dev/null', cwd=repo)
    (repo / 'a').write_text('published')
    sh('git', 'add', '.', cwd=repo); sh('git', 'commit', '-qm', 'published', cwd=repo)
    sh('git', 'remote', 'add', 'origin', str(remote), cwd=repo)
    sh('git', 'push', '-q', 'origin', 'main', cwd=repo)
    sh('git', 'checkout', '-qb', 'local', cwd=repo)
    (repo / 'a').write_text('only local')
    sh('git', 'commit', '-qam', 'local', cwd=repo)
    sh('git', 'tag', '-am', 'local tag', 'local-tag', cwd=repo)
    tag = sh('git', 'rev-parse', 'refs/tags/local-tag', cwd=repo)
    head = sh('git', 'rev-parse', 'HEAD', cwd=repo)
    for target in (repo / 'a', repo): os.utime(target, (OLD, OLD))
    monkeypatch.setattr(c.ws.Repo, '_archive_destination', lambda *a: 'origin')
    monkeypatch.setattr(c, 'usage_anchors', lambda: {})
    row = c.plan_clone(str(repo), [str(root)], {}, {})
    assert row['action'] == 'archive+remove', row
    execute_single_clone(c, row, [str(root)], {}, 'real')
    assert not repo.exists()
    refs = sh('git', 'for-each-ref', '--format=%(objectname)', cwd=remote).splitlines()
    assert tag in refs and head in refs


def test_tmp_clone_discovery_does_not_include_linked_worktree_or_symlink(clone_case, monkeypatch, tmp_path, capsys):
    c, repo, root, state = clone_case
    linked = root / 'linked'; linked.mkdir(); (linked / '.git').write_text('gitdir: somewhere')
    (root / 'alias').symlink_to(repo, target_is_directory=True)
    monkeypatch.setattr(c, 'ROOTS', (str(root),))
    monkeypatch.setattr(c, 'usage_anchors', lambda: {})
    monkeypatch.setattr(c, 'reference_index', lambda *a: {})
    assert c.main(['--quiet', '--state-dir', str(tmp_path / 'logs')]) == 0
    assert repo.exists() and not capsys.readouterr().out
    rows = [json.loads(x) for x in next((tmp_path / 'logs').glob('tmp-clone-sweep-*.jsonl')).read_text().splitlines()]
    assert len(rows) == 1 and rows[0]['path'] == str(repo)


def test_tmp_clone_proc_unknown_refuses_whole_run(clone_case, monkeypatch, tmp_path, capsys):
    c, repo, root, state = clone_case
    monkeypatch.setattr(c, 'ROOTS', (str(root),))
    monkeypatch.setattr(c, 'usage_anchors', mock.Mock(side_effect=c.ws.ScanIncomplete('process scan incomplete')))
    assert c.main(['--execute', '--quiet', '--state-dir', str(tmp_path / 'logs')]) == 1
    assert repo.exists() and 'scan incomplete' in capsys.readouterr().err


def test_pnpm_failure_after_prune_records_after_size(pnpm_case, monkeypatch):
    p, store, root = pnpm_case
    original = p.ws.run
    def fail_after_deletion(cmd, **kw):
        result = original(cmd, **kw)
        if cmd[-2:] == ['store', 'prune']:
            raise subprocess.CalledProcessError(1, cmd, '', 'partial prune failed')
        return result
    monkeypatch.setattr(p.ws, 'run', fail_after_deletion)
    assert p.main(['--execute', '--state-dir', str(root / 'logs')]) == 1
    row = json.loads(next((root / 'logs').glob('pnpm*.jsonl')).read_text().splitlines()[-1])
    assert row['after_bytes'] < row['before_bytes']


def test_tmp_clone_reference_scan_handles_non_git_cache_markers(clone_case, monkeypatch):
    c, repo, root, state = clone_case
    fixture = root / 'fixture'; fixture.mkdir(); (fixture / '.git').write_text('not a gitfile')
    original = c.ws.git
    def config_only(path, *args, **kw):
        if str(path) == str(fixture):
            raise subprocess.CalledProcessError(128, ['git'], '', 'fatal: invalid gitfile format')
        if args[0] == 'config': return subprocess.CompletedProcess([], 1, '', '')
        return original(path, *args, **kw)
    monkeypatch.setattr(c.ws, 'git', config_only)
    assert c.reference_index([str(root)], [str(repo)]) == {}


@pytest.mark.parametrize('args', [
    ['pnpm', '--dir', '/project', 'install'],
    ['node', '--require', '/tracer.js', '/usr/bin/pnpm.cjs', 'add', 'dep'],
])
def test_pnpm_installers_with_flags_and_process_titles(args):
    p = load_upkeep('pnpm_store_prune')
    assert p.installing(args)


def test_tmp_clone_partial_du_is_not_a_reclaimable_size(monkeypatch):
    c = load_upkeep('tmp_clone_sweep')
    monkeypatch.setattr(c.ws, 'run', lambda *a, **kw: subprocess.CompletedProcess([], 1, '123 /incomplete\n', 'permission denied'))
    rows = [{'path': '/unused'}]
    c.ws.measure(rows)
    assert rows[0]['bytes'] is None


@pytest.mark.parametrize('kind', ['bb', 'bb-failed', 'docker-unknown', 'proc-unknown'])
def test_tmp_clone_usage_probes_reserve_environment_paths(clone_case, monkeypatch, kind):
    c, repo, root, state = clone_case
    bindir = Path(c.ws.ENV['PATH'].split(':')[0])
    bb = bindir / 'bb'
    bb.write_text('#!/usr/bin/env python3\nimport sys, json\n' +
        ('sys.exit(1)\n' if kind == 'bb-failed' else f'print(json.dumps([{{"id":"env","path":{str(repo / "child")!r},"status":"ready"}}]))\n'))
    bb.chmod(0o755)
    monkeypatch.setattr(c.ws, 'process_anchors', mock.Mock(side_effect=c.ws.ScanIncomplete('process unknown')) if kind == 'proc-unknown' else lambda a: None)
    monkeypatch.setattr(c.ws, 'docker_anchors', mock.Mock(side_effect=c.ws.ScanIncomplete('docker unknown')) if kind == 'docker-unknown' else lambda a: None)
    if kind == 'bb':
        assert 'BB environment' in c.ws.anchored(c.usage_anchors(), str(repo))
    else:
        with pytest.raises(Exception): c.usage_anchors()


def test_tmp_clone_missing_proc_root_is_unknown(monkeypatch):
    c = load_upkeep('tmp_clone_sweep')
    monkeypatch.setattr(c.ws.os, 'listdir', mock.Mock(side_effect=FileNotFoundError('/proc unavailable')))
    with pytest.raises(c.ws.ScanIncomplete): c.ws.process_anchors({})


def test_tmp_clone_reference_scan_skips_dead_linked_gitfiles(clone_case, monkeypatch):
    c, repo, root, state = clone_case
    dead = root / 'dead'; dead.mkdir(); (dead / '.git').write_text('gitdir: /does-not-exist/gitdir\n')
    original = c.ws.git
    def fake(path, *args, **kw):
        if str(path) == str(dead): raise subprocess.CalledProcessError(128, ['git'], '', 'not a git repository')
        if args[0] == 'config': return subprocess.CompletedProcess([], 1, '', '')
        return original(path, *args, **kw)
    monkeypatch.setattr(c.ws, 'git', fake)
    assert c.reference_index([str(root)], [str(repo)]) == {}


def test_tmp_clone_reference_scan_handles_empty_git_directory(clone_case, monkeypatch):
    c, repo, root, state = clone_case
    fixture = root / 'empty'; (fixture / '.git').mkdir(parents=True)
    original = c.ws.git
    def fake(path, *args, **kw):
        if str(path) == str(fixture) and args[0] == 'rev-parse':
            return subprocess.CompletedProcess([], 128, '', 'fatal: not a git repository') if kw.get('check') is False else (_ for _ in ()).throw(subprocess.CalledProcessError(128, ['git'], '', 'fatal: not a git repository'))
        if args[0] == 'config': return subprocess.CompletedProcess([], 1, '', '')
        return original(path, *args, **kw)
    monkeypatch.setattr(c.ws, 'git', fake)
    assert c.reference_index([str(root)], [str(repo)]) == {}


def test_tmp_clone_last_network_window_cannot_hide_new_write(clone_case, monkeypatch):
    c, repo, root, state = clone_case
    row = clone_plan(clone_case)
    original = c.ws.git
    calls = []
    def write_during_last_proof(path, *args, **kw):
        result = original(path, *args, **kw)
        if args[0] == 'ls-remote':
            calls.append(1)
            if len(calls) == 2: (repo / 'a').write_text('new work while remote was queried')
        return result
    monkeypatch.setattr(c.ws, 'git', write_during_last_proof)
    monkeypatch.setattr(c, 'usage_anchors', lambda: {})
    monkeypatch.setattr(c, 'reference_index', lambda *a: {})
    try:
        execute_single_clone(c, row, [str(root)], {}, 'test')
    except c.ws.Keep as exc:
        assert 'active within' in str(exc)
    if len(calls) >= 2:
        assert repo.exists()  # a late network query introduced real new work
    else:
        assert row['result'] == 'removed'  # no late query, so the mutation never occurred


def test_tmp_clone_new_reference_during_archive_is_rechecked(clone_case, monkeypatch):
    c, repo, root, state = clone_case
    row = clone_plan(clone_case, local_branch=True)
    monkeypatch.setattr(c, 'usage_anchors', lambda: {})
    def refreshed(*args):
        assert json.loads(state.read_text()).get('archives')
        return {str(repo): 'objects alternates reference: newly changed repo'}
    monkeypatch.setattr(c, 'reference_index', refreshed)
    with pytest.raises(c.ws.Keep, match='alternates reference'): execute_single_clone(c, row, [str(root)], {}, 'test')
    assert repo.exists()


@pytest.mark.parametrize('incomplete', [False, True])
def test_tmp_clone_batch_refreshes_after_all_network_and_fails_closed(clone_case, monkeypatch, tmp_path, capsys, incomplete):
    c, repo, root, state = clone_case
    second = root / 'clone2'; (second / '.git').mkdir(parents=True); (second / 'a').write_text('source')
    for p in (second, second / 'a'): os.utime(p, (OLD, OLD))
    monkeypatch.setattr(c, 'ROOTS', (str(root),))
    monkeypatch.setattr(c, 'usage_anchors', lambda: {})
    prepared = []
    original = c.prepare_clone
    def prepare(*args):
        original(*args)
        prepared.append(args[0]['path'])
    monkeypatch.setattr(c, 'prepare_clone', prepare)
    scans = []
    def refs(*args):
        scans.append(1)
        if len(scans) == 1: return {}
        assert len(prepared) == 2
        if incomplete: raise c.ws.ScanIncomplete('reference unknown')
        return {str(repo): 'remote URL reference: changed while archiving'}
    monkeypatch.setattr(c, 'reference_index', refs)
    result = c.main(['--execute', '--quiet', '--state-dir', str(tmp_path / 'logs')])
    assert repo.exists() and second.exists() is incomplete
    assert len(scans) == 2
    assert result == (1 if incomplete else 0)
    if incomplete: assert 'reference unknown' in capsys.readouterr().err


def test_tmp_clone_remote_inside_clone_is_not_a_recovery_copy(clone_case):
    c, repo, root, state = clone_case
    row = clone_plan(clone_case, url=str(repo / '.git' / 'remote.git'))
    assert row['action'] == 'keep' and 'no personal or internal remote' in row['reason']


def test_tmp_clone_bare_repository_alternate_is_a_reference(clone_case, monkeypatch):
    c, repo, root, state = clone_case
    bare = root / 'bare.git'
    (bare / 'objects' / 'info').mkdir(parents=True); (bare / 'refs').mkdir()
    (bare / 'HEAD').write_text('ref: refs/heads/main\n'); (bare / 'config').write_text('[core]\n bare = true\n')
    (bare / 'objects' / 'info' / 'alternates').write_text(str(repo / '.git' / 'objects') + '\n')
    original = c.ws.git
    def fake(path, *args, **kw):
        if str(path) == str(bare) and args[0] == 'rev-parse': return subprocess.CompletedProcess([], 0, str(bare), '')
        if args[0] == 'config': return subprocess.CompletedProcess([], 1, '', '')
        return original(path, *args, **kw)
    monkeypatch.setattr(c.ws, 'git', fake)
    assert 'alternates reference' in c.reference_index([str(root)], [str(repo)])[str(repo)]


def test_tmp_clone_split_fetch_push_url_deletes_after_verified_archive(tmp_path, monkeypatch):
    c = load_upkeep('tmp_clone_sweep')
    helper = WorktreeSweepTests('test_dry_run_changes_nothing'); helper.setUp()
    try:
        repo = helper.main
        fork = Path(helper.temp.name) / 'fork.git'
        sh('git', 'init', '-q', '--bare', '-b', 'main', str(fork))
        sh('git', 'remote', 'set-url', '--push', 'origin', str(fork), cwd=repo)
        (repo / 'a.txt').write_text('only in local branch')
        sh('git', 'commit', '-qam', 'local fork work', cwd=repo)
        head = sh('git', 'rev-parse', 'HEAD', cwd=repo)
        for parent, dirs, files in os.walk(repo):
            dirs[:] = [x for x in dirs if x != '.git']
            for name in files: os.utime(Path(parent) / name, (OLD, OLD))
            os.utime(parent, (OLD, OLD))
        monkeypatch.setattr(c.ws.Repo, '_archive_destination', lambda *a: 'origin')
        monkeypatch.setattr(c, 'usage_anchors', lambda: {})
        row = c.plan_clone(str(repo), [str(helper.code)], {}, {})
        assert row['action'] == 'archive+remove'
        execute_single_clone(c, row, [str(helper.code)], {}, 'split')
        assert not repo.exists() and row['archives']
        assert head in sh('git', 'for-each-ref', '--format=%(objectname)', cwd=fork).splitlines()
        assert head not in sh('git', 'for-each-ref', '--format=%(objectname)', cwd=helper.bare).splitlines()
    finally:
        helper.doCleanups()


@pytest.mark.parametrize('change,reason', [({'dirty': '?? new-work\n'}, 'dirty'), ({'ignored': '.env\0'}, 'ignored credential'), ({'stash': 'new stash'}, 'stash')])
def test_tmp_clone_final_local_guards_run_after_reference_io(clone_case, monkeypatch, change, reason):
    c, repo, root, state = clone_case
    row = clone_plan(clone_case)
    monkeypatch.setattr(c, 'usage_anchors', lambda: {})
    def change_during_scan(*args):
        s = json.loads(state.read_text()); s.update(change); state.write_text(json.dumps(s))
        return {}
    monkeypatch.setattr(c, 'reference_index', change_during_scan)
    with pytest.raises(c.ws.Keep, match=reason): execute_single_clone(c, row, [str(root)], {}, 'test')
    assert repo.exists()


@pytest.mark.parametrize('name', ['tmp_clone_sweep.py', 'pnpm_store_prune.py'])
def test_storage_snapshot_help_does_not_write_bytecode(tmp_path, name):
    source = Path(__file__).resolve().parents[1] / '.claude/skills/devcloud-storage-upkeep/scripts'
    # Both retired CLI names now delegate to the one full-disk entrypoint.
    for f in dict.fromkeys((name, 'worktree_sweep.py', 'tmp_clone_sweep.py', 'git_tree_sweep.py', 'local_storage_inventory.py')):
        shutil.copy2(source / f, tmp_path / f)
    before = sorted(p.name for p in tmp_path.iterdir())
    subprocess.run(['python3', '-I', str(tmp_path / name), '--help'], check=True, capture_output=True, text=True)
    assert sorted(p.name for p in tmp_path.iterdir()) == before


def test_tmp_clone_internal_origin_pushurl_cannot_cross_to_github(clone_case, monkeypatch):
    c, repo, root, state = clone_case
    original = c.ws.git
    def split(path, *args, **kw):
        if args[:2] == ('remote', 'get-url') and '--push' in args:
            return subprocess.CompletedProcess([], 0, 'https://github.com/hxy91819/public-copy.git\n', '')
        return original(path, *args, **kw)
    monkeypatch.setattr(c.ws, 'git', split)
    row = clone_plan(clone_case, unpublished=True, url='https://git.example.invalid/team/internal-project.git')
    assert row['action'] == 'keep' and 'no personal or internal remote' in row['reason']


@pytest.mark.parametrize('args,busy', [
    (['npm', 'install'], False), (['npm exec vite --host 127.0.0.1'], False),
    (['npx', 'pnpm@9', 'install'], False), (['vite'], False), (['yarn', 'install'], False),
    (['pnpm', 'exec', 'install'], False), (['pnpm', 'run', 'install'], False),
    (['pnpm', 'start', 'install'], False), (['pnpm', 'build', 'add'], False),
    (['node', 'app.js', 'pnpm', 'install'], False),
    (['node', '/usr/bin/npm-cli.js', 'install'], False),
    (['pnpm', '--filter', 'install', 'run', 'dev'], False),
    (['pnpm', '--store-dir', 'install', 'store', 'path'], False),
    (['pnpm', 'store', 'path'], False), (['pnpm', 'store', 'status'], False),
    (['pnpm', 'install'], True), (['pnpm', '-r', 'i'], True),
    (['pnpm', '--dir', '/project', 'add', 'dep'], True),
    (['pnpm', 'up'], True), (['pnpm', 'remove', 'dep'], True),
    (['pnpm', 'fetch'], True), (['pnpm', 'import'], True),
    (['pnpm', 'dlx', 'tool'], True), (['pnpm', 'rebuild'], True),
    (['pnpm', 'store', 'prune'], True), (['pnpm', 'store', 'add', 'dep'], True),
    (['node', '--require', '/tracer.js', '/bin/pnpm.cjs', 'install'], True),
    (['corepack', 'pnpm', '--filter=x', 'install'], True),
    (['pnpm install'], True),
])
def test_pnpm_only_store_writers_block(args, busy):
    assert load_upkeep('pnpm_store_prune').installing(args) is busy


@pytest.fixture
def multi_store_case(tmp_path, monkeypatch):
    p = load_upkeep('pnpm_store_prune')
    monkeypatch.setattr(p.local, 'mounts', lambda: {str(tmp_path): 'ext4'})
    root = tmp_path / 'store'
    for version in ('v3','v10','v11'):
        (root/version).mkdir(parents=True)
        (root/version/'cached').write_bytes(b'x'*8192)
        (root/version/'files').mkdir()
        if version == 'v10':
            (root/version/'index').mkdir()
        if version == 'v11':
            (root/version/'index.db').touch()
    bindir=tmp_path/'bin';bindir.mkdir();state=tmp_path/'state.json';state.write_text('{}')
    body=r'''#!/usr/bin/env python3
import json,os,sys
from pathlib import Path
s=json.load(open(os.environ['MULTI_STATE']));a=sys.argv[1:];major=12
if Path(sys.argv[0]).name=='npx':
    major=int(a[1].split('@')[1]);a=a[2:]
versions={9:'v3',10:'v10',12:'v11'}
s.setdefault('calls',[]).append({'major':major,'args':a});json.dump(s,open(os.environ['MULTI_STATE'],'w'))
if s.get('unavailable')==major:sys.exit(1)
if a==['--version']:print(str(major)+'.0.0');sys.exit(0)
root=Path(os.environ['MULTI_ROOT'])
if '--store-dir' in a:
    at=a.index('--store-dir');root=Path(a[at+1]);a=a[:at]+a[at+2:]
version=versions[major]
if s.get('mismatch')==major:version='v99'
if a==['store','path']:print(root/version)
elif a==['store','prune']:
    (root/version/'cached').unlink(missing_ok=True)
    if s.get('prune_failure')==major:sys.exit(1)
else:sys.exit(2)
'''
    for name in ('pnpm','npx'):
        f=bindir/name;f.write_text(body);f.chmod(0o755)
    monkeypatch.setattr(p.ws,'ENV',dict(p.ws.ENV,PATH=str(bindir)+':'+os.environ['PATH'],MULTI_ROOT=str(root),MULTI_STATE=str(state)))
    monkeypatch.setattr(p,'package_process_state',lambda:(1,'idle'))
    monkeypatch.setattr(p, 'installed_pnpm', lambda: [str(bindir / 'pnpm')])
    monkeypatch.setattr(p, 'discovery_paths', lambda failures: [])
    monkeypatch.setattr(p.Path, 'home', classmethod(lambda cls: tmp_path / 'home'))
    (tmp_path / 'home').mkdir()
    return p,root,state,tmp_path/'logs'


def test_pnpm_all_versions_use_same_explicit_root_and_matching_major(multi_store_case):
    p,root,state,logs=multi_store_case
    assert p.main(['--execute','--state-dir',str(logs)])==0
    assert all(not (root/v/'cached').exists() for v in ('v3','v10','v11'))
    rows=[json.loads(s) for s in next(logs.glob('pnpm*.jsonl')).read_text().splitlines()]
    assert {r['version']:r['pnpm_major'] for r in rows}=={'v3':9,'v10':10,'v11':12}
    assert all(r['before_bytes']>r['after_bytes'] and r['result']=='pruned' for r in rows)
    calls=json.loads(state.read_text())['calls']
    for c in calls:
        if c['args'][-2:]==['store','prune']:
            assert c['args'][:2]==['--store-dir',str(root)]


@pytest.mark.parametrize('failure', ['unavailable','mismatch','prune_failure'])
def test_pnpm_version_failures_preserve_or_log_and_continue(multi_store_case,failure):
    p,root,state,logs=multi_store_case
    state.write_text(json.dumps({failure:9}))
    result=p.main(['--execute','--state-dir',str(logs)])
    assert result==(1 if failure=='prune_failure' else 0)
    rows=[json.loads(s) for s in next(logs.glob('pnpm*.jsonl')).read_text().splitlines()]
    row=next(r for r in rows if r['version']=='v3')
    assert row['result']==('failed' if failure=='prune_failure' else 'skipped')
    assert row.get('reason')
    assert all(not (root/v/'cached').exists() for v in ('v10','v11'))
    assert (root/'v3'/'cached').exists() is (failure!='prune_failure')
    assert row['after_bytes'] is not None


def test_pnpm_multi_store_dry_run_and_unknown_do_not_prune(multi_store_case,monkeypatch,capsys):
    p,root,state,logs=multi_store_case
    assert p.main(['--quiet','--state-dir',str(logs)])==0
    assert all((root/v/'cached').exists() for v in ('v3','v10','v11'))
    rows=[json.loads(s) for s in next(logs.glob('pnpm*.jsonl')).read_text().splitlines()]
    assert {r['version'] for r in rows}=={'v3','v10','v11'}
    monkeypatch.setattr(p,'package_process_state',lambda:(2,'unknown proc'))
    assert p.main(['--execute','--quiet','--state-dir',str(logs)])==0
    assert all((root/v/'cached').exists() for v in ('v3','v10','v11'))
    assert not capsys.readouterr().out


@pytest.fixture
def lint_case(tmp_path,monkeypatch):
    p=_load_go_cache_trim()
    go=tmp_path/'go';go.mkdir();(go/'README').write_text(README_LINE)
    lint=tmp_path/'lint';lint.mkdir();(lint/'README').write_text('This directory holds cached build artifacts from golangci-lint.\n')
    link=tmp_path/'golangci-lint';link.symlink_to(lint,target_is_directory=True)
    monkeypatch.setattr(p,'cache_directory',lambda:str(go))
    monkeypatch.setattr(p,'lint_cache_directory',lambda:os.path.realpath(link),raising=False)
    for bucket,age in [('aa',25),('bb',23)]:
        d=lint/bucket;d.mkdir();f=d/(bucket*32+'-d');f.write_bytes(b'x'*1024)
        os.utime(f,(time.time()-age*3600,)*2)
    return p,go,lint


def test_golangci_shared_cache_follows_root_symlink_and_preserves_recent(lint_case,capsys):
    p,go,lint=lint_case
    assert p.main([])==0
    assert 'golangci-lint' in capsys.readouterr().out
    old=lint/'aa'/('aa'*32+'-d');recent=lint/'bb'/('bb'*32+'-d')
    assert old.exists()
    assert p.main(['--execute'])==0
    assert not old.exists() and recent.exists()


@pytest.mark.parametrize('bad', ['readme','symlink','non_matching'])
def test_golangci_invalid_targets_are_preserved(lint_case,bad):
    p,go,lint=lint_case
    old=lint/'aa'/('aa'*32+'-d')
    (lint/'cc').mkdir(); buddy=lint/'cc'/('cc'*32+'-a'); buddy.write_bytes(b'old buddy')
    os.utime(buddy,(OLD,OLD))
    if bad=='readme':(lint/'README').write_text('wrong cache\n')
    elif bad=='symlink':
        old.unlink();outside=lint.parent/'outside';outside.write_text('keep');old.symlink_to(outside)
    else:
        old.rename(old.parent/'notes.txt');old=old.parent/'notes.txt'
    assert p.main(['--execute','--quiet'])==(1 if bad=='readme' else 0)
    assert old.exists()
    assert buddy.exists() is (bad=='readme')


def test_pnpm_writer_executable_path_can_contain_spaces():
    assert load_upkeep('pnpm_store_prune').installing(['/tools with space/pnpm','install'])


def test_npm_process_title_is_ignored_even_with_unmatched_quotes():
    assert not load_upkeep('pnpm_store_prune').installing(["npm exec vite --define='unterminated"])


def test_pnpm_process_parse_error_is_unknown(monkeypatch):
    p=load_upkeep('pnpm_store_prune')
    monkeypatch.setattr(p.os,'listdir',lambda _:['123'])
    monkeypatch.setattr(p,'installing',mock.Mock(side_effect=ValueError('bad title')))
    with mock.patch('builtins.open',mock.mock_open(read_data=b'pnpm\0install\0')):
        assert p.package_process_state()[0]==2


def test_pnpm_old_stores_are_pruned_when_current_version_directory_is_absent(multi_store_case):
    p,root,state,logs=multi_store_case
    shutil.rmtree(root/'v11')
    assert p.main(['--execute','--state-dir',str(logs)])==0
    assert all(not (root/v/'cached').exists() for v in ('v3','v10'))
    rows=[json.loads(s) for s in next(logs.glob('pnpm*.jsonl')).read_text().splitlines()]
    assert {r['version'] for r in rows}=={'v3','v10'}


@pytest.mark.parametrize('args', [
    ['pnpm','--npmrc-auth-file','/auth','install'],
    ['pnpm','--https-proxy','http://proxy','fetch'],
])
def test_pnpm_native_rc_option_operands_do_not_hide_store_writer(args):
    assert load_upkeep('pnpm_store_prune').installing(args)


@pytest.mark.parametrize('args,busy', [
    *[(['pnpm', command], True) for command in
      ('ci', 'clean-install', 'install-clean', 'ic', 'install-test', 'it', 'pipeline', 'create')],
    *[(['pnpm', wrapper, 'install'], True) for wrapper in ('recursive', 'multi', 'm')],
    *[(['pnpm', wrapper, 'run', 'install'], False) for wrapper in ('recursive', 'multi', 'm')],
    (['pnpm', 'recursive', '--filter', 'install', 'exec', 'vite'], False),
    (['pnpm', 'recursive', '--filter', 'run', 'install'], True),
    (['pnpx', 'vite'], True), (['pnx', 'vite'], True),
    (['node', '/usr/bin/pnpx.cjs', 'vite'], True),
    (['pnpx vite'], True), (['corepack', 'pnpx', 'vite'], True),
    (['pnpm', 'pnpx', 'vite'], True), (['pnpm', 'pnx', 'vite'], True),
])
def test_pnpm_writer_aliases_and_recursive_script_consumers(args, busy):
    assert load_upkeep('pnpm_store_prune').installing(args) is busy


@pytest.mark.parametrize('flag,value', [
    ('--node-linker', 'hoisted'), ('--lockfile-dir', '/tmp/lock'),
    ('--cpu', 'x64'), ('--os', 'linux'), ('--libc', 'glibc'),
    ('--fetch-timeout', '10000'), ('--fetch-warn-timeout-ms', '1000'),
    ('--fetch-min-speed-ki-bps', '10'), ('--user-agent', 'install'),
    ('--pnpr-server', 'http://localhost'), ('--allow-build', 'sharp'),
    ('--merge-git-branch-lockfiles-branch-pattern', 'main'),
])
def test_pnpm_value_options_before_command_preserve_writer_and_consumer(flag, value):
    p = load_upkeep('pnpm_store_prune')
    assert p.installing(['pnpm', flag, value, 'install'])
    assert not p.installing(['pnpm', flag, value, 'run', 'install'])


@pytest.mark.parametrize('args,busy', [
    (['pnpm', '--', 'install'], True), (['pnpm', '--', 'run', 'install'], False),
    (['node', '--', '/usr/bin/pnpm.cjs', 'install'], True),
    (['node', '--env-file', '/tmp/env', '/usr/bin/pnpm.cjs', 'install'], True),
    (['node', '--title', 'install', '/usr/bin/pnpm.cjs', 'install'], True),
    (['node', '--title', 'install', '/usr/bin/pnpm.cjs', 'run', 'install'], False),
])
def test_pnpm_node_options_and_option_terminator(args, busy):
    assert load_upkeep('pnpm_store_prune').installing(args) is busy


@pytest.mark.parametrize('args', [
    ['pnpm', alias] for alias in ('rb', 'uni', 'ln', 'dislink', 'prune')
] + [['pnpm', 'pm', 'install']])
def test_pnpm_verified_remaining_writer_aliases(args):
    assert load_upkeep('pnpm_store_prune').installing(args)


@pytest.fixture
def watermark_case(tmp_path, monkeypatch):
    w = load_upkeep('storage_watermark_brake')
    monkeypatch.setattr(w, 'STATE', tmp_path / 'state' / 'watermark.json')
    monkeypatch.setattr(w, 'available', lambda disk: 200 * w.GIB)
    calls = []
    def fake_bb(*args):
        calls.append(args)
        return '[]' if args[:2] == ('automation', 'runs') else '{}'
    monkeypatch.setattr(w, 'bb', fake_bb)
    # No test can escape to the real clean-tmp launcher or any other command.
    monkeypatch.setattr(w.subprocess, 'run', mock.Mock(side_effect=AssertionError('unmocked command')))
    return w, calls


@pytest.mark.parametrize('gib,expected', [(0, 'danger'), (49, 'danger'), (50, 'warning'),
                                        (149, 'warning'), (150, None), (200, None)])
def test_watermark_thresholds(gib, expected):
    w = load_upkeep('storage_watermark_brake')
    assert w.level(gib * w.GIB) == expected


@pytest.mark.parametrize('disk,expected', [
    ('/', ['auto_vad6yvkpdeq', '/var/tmp']),
    ('/data', ['auto_1ih1erjpbqo', 'auto_hukidoavox0', 'auto_yfr5p14dvnc', '/data/system-tmp']),
])
def test_watermark_selects_only_low_disk_and_prints_trigger_summary(watermark_case, monkeypatch, capsys, disk, expected):
    w, calls = watermark_case
    monkeypatch.setattr(w, 'available', lambda p: (100 if p == disk else 200) * w.GIB)
    invoked = []
    monkeypatch.setattr(w, 'trigger', lambda aid: invoked.append(aid) or 'triggered')
    assert w.main([]) == 0
    output = capsys.readouterr().out
    assert len(output.splitlines()) == 1 and f'{disk} warning' in output
    assert invoked == expected
    assert len(calls) == 1 and calls[0][:3] == ('thread', 'tell', 'thr_tikzbd34dg')


def test_watermark_healthy_is_silent_and_does_not_create_state(watermark_case, capsys):
    w, calls = watermark_case
    assert w.main([]) == 0
    assert capsys.readouterr().out == '' and not calls
    assert not w.STATE.parent.exists()


def test_watermark_cooldown_silent_and_expiry_retriggers(watermark_case, monkeypatch, capsys):
    w, calls = watermark_case
    now = [100000]
    monkeypatch.setattr(w.time, 'time', lambda: now[0])
    monkeypatch.setattr(w, 'available', lambda _: 100 * w.GIB)
    fired = []
    monkeypatch.setattr(w, 'trigger', lambda aid: fired.append(aid) or 'triggered')
    assert w.main([]) == 0
    capsys.readouterr()
    snapshot = w.STATE.read_bytes()
    for minutes in (15, 30, 60, 119):
        now[0] = 100000 + minutes * 60
        assert w.main([]) == 0
        assert capsys.readouterr().out == ''
        assert w.STATE.read_bytes() == snapshot
    assert len(calls) == 1 and len(fired) == 5
    now[0] = 100000 + 7200
    assert w.main([]) == 0
    assert capsys.readouterr().out == ''
    assert len(calls) == 1 and len(fired) == 10
    assert json.loads(w.STATE.read_text())['/data']['ts'] == now[0]


def test_watermark_drop_is_since_last_notice_and_recovery_resets(watermark_case, monkeypatch, capsys):
    w, calls = watermark_case
    now, free = [100000], [140]
    monkeypatch.setattr(w.time, 'time', lambda: now[0])
    monkeypatch.setattr(w, 'available', lambda p: (free[0] if p == '/data' else 200) * w.GIB)
    trigger = mock.Mock(return_value='triggered')
    monkeypatch.setattr(w, 'trigger', trigger)
    for gib, notices, baseline in [(140, 1, 140), (121, 1, 140), (120, 2, 120), (119, 2, 120),
                                  (150, 2, 120), (159, 2, 120), (149, 2, 120),
                                  (160, 2, None), (155, 2, None), (149, 3, 149)]:
        now[0] += w.COOLDOWN
        free[0] = gib
        previous = len(calls)
        before_dispatch = trigger.call_count
        assert w.main([]) == 0
        out, err = capsys.readouterr()
        assert bool(out) == (notices > previous) and not err
        assert len(calls) == notices
        state = json.loads(w.STATE.read_text()).get('/data', {})
        assert state.get('last_notified_available_bytes') == (baseline * w.GIB if baseline else None)
        if gib >= 150:
            assert trigger.call_count == before_dispatch
    assert trigger.call_count == 6 * len(w.TASKS['/data'])


def test_watermark_existing_state_does_not_repeat_first_notice(watermark_case, monkeypatch, capsys):
    w, calls = watermark_case
    w.save({'/data': {'level': 'warning', 'ts': 1}})
    monkeypatch.setattr(w, 'available', lambda p: (140 if p == '/data' else 200) * w.GIB)
    monkeypatch.setattr(w, 'trigger', lambda _: 'triggered')
    assert w.main([]) == 0
    assert capsys.readouterr().out == '' and not calls
    state = json.loads(w.STATE.read_text())['/data']
    assert state['warning_baseline_bytes'] == 140 * w.GIB
    assert 'last_notified_available_bytes' not in state


@pytest.mark.parametrize('failure, code', [(OSError('launcher failed'), 1), ('unknown', 0)])
def test_watermark_repeated_warning_notifies_on_dispatch_failure(watermark_case, monkeypatch, capsys, failure, code):
    w, calls = watermark_case
    w.save({'/data': {'level': 'warning', 'ts': 1, 'last_notified_available_bytes': 101 * w.GIB}})
    monkeypatch.setattr(w, 'available', lambda p: (100 if p == '/data' else 200) * w.GIB)
    def dispatch(aid):
        if aid == w.TASKS['/data'][0][1]:
            if isinstance(failure, Exception):
                raise failure
            return w.UNKNOWN
        return 'triggered'
    monkeypatch.setattr(w, 'trigger', dispatch)
    assert w.main([]) == code
    assert 'warning' in capsys.readouterr().out
    assert len(calls) == 1


def test_watermark_danger_notifies_each_cooldown(watermark_case, monkeypatch, capsys):
    w, calls = watermark_case
    now = [100000]
    monkeypatch.setattr(w.time, 'time', lambda: now[0])
    monkeypatch.setattr(w, 'available', lambda p: (40 if p == '/data' else 200) * w.GIB)
    monkeypatch.setattr(w, 'trigger', lambda _: 'triggered')
    for _ in range(2):
        assert w.main([]) == 0
        assert 'danger' in capsys.readouterr().out
        now[0] += w.COOLDOWN
    assert len(calls) == 2


def test_watermark_escalation_notifies_but_downgrade_stays_silent(watermark_case, monkeypatch, capsys):
    w, calls = watermark_case
    free = [100]
    monkeypatch.setattr(w, 'available', lambda _: free[0] * w.GIB)
    monkeypatch.setattr(w, 'trigger', lambda _: 'triggered')
    assert w.main([]) == 0
    capsys.readouterr()
    free[0] = 40
    assert w.main([]) == 0
    assert 'danger' in capsys.readouterr().out and len(calls) == 2
    free[0] = 100
    assert w.main([]) == 0
    assert capsys.readouterr().out == '' and len(calls) == 2


@pytest.mark.parametrize('existing', [False, True])
def test_watermark_preview_has_zero_bb_calls_and_zero_state_changes(watermark_case, monkeypatch, capsys, existing):
    w, calls = watermark_case
    monkeypatch.setattr(w, 'available', lambda _: 40 * w.GIB)
    if existing:
        w.STATE.parent.mkdir()
        w.STATE.write_text('{"/": {"level": "warning", "ts": 1}}\n')
    before = w.STATE.read_bytes() if existing else None
    assert w.main(['--dry-run']) == 0
    assert 'would trigger' in capsys.readouterr().out
    assert not calls and w.subprocess.run.call_count == 0
    assert (w.STATE.read_bytes() if w.STATE.exists() else None) == before
    if not existing:
        assert not w.STATE.parent.exists()


@pytest.mark.parametrize('reply', ['bad json', '{}', '[{}]', '[{"status":"mystery"}]', None])
def test_watermark_query_unknown_never_triggers(watermark_case, monkeypatch, capsys, reply):
    w, calls = watermark_case
    def fake_bb(*args):
        calls.append(args)
        if args[:2] == ('automation', 'runs'):
            if reply is None:
                raise subprocess.TimeoutExpired('bb', 8)
            return reply
        return '{}'
    monkeypatch.setattr(w, 'bb', fake_bb)
    monkeypatch.setattr(w, 'TASKS', {'/': [], '/data': [('docker', 'auto-stub')]})
    monkeypatch.setattr(w, 'available', lambda p: (40 if p == '/data' else 200) * w.GIB)
    assert w.main([]) == 0
    assert 'unknown (查询失败，跳过)' in capsys.readouterr().out
    assert not any(c[:2] == ('automation', 'run') for c in calls)


def test_watermark_running_task_is_skipped(watermark_case, monkeypatch):
    w, calls = watermark_case
    monkeypatch.setattr(w, 'bb', lambda *a: calls.append(a) or '[{"status":"running"}]')
    assert w.trigger('auto-stub') == 'running'
    assert len(calls) == 1 and calls[0][1] == 'runs'


def test_watermark_internal_failure_is_nonzero(watermark_case, monkeypatch, capsys):
    w, calls = watermark_case
    monkeypatch.setattr(w, 'available', lambda p: (40 if p == '/' else 200) * w.GIB)
    monkeypatch.setattr(w, 'trigger', mock.Mock(side_effect=OSError('launcher failed')))
    assert w.main([]) == 1
    assert 'failed (launcher failed)' in capsys.readouterr().out


@pytest.fixture
def runner_case(tmp_path, monkeypatch):
    r = load_upkeep('clean_tmp_runner')
    for name, path in [('LOCK', 'cleanup.lock'), ('LOG', 'ledger.jsonl'), ('STDERR', 'stderr.log')]:
        monkeypatch.setattr(r, name, tmp_path / path)
    monkeypatch.setattr(r.subprocess, 'run', mock.Mock(side_effect=AssertionError('real cleanup forbidden')))
    monkeypatch.setattr(r.subprocess, 'Popen', mock.Mock(side_effect=AssertionError('real cleanup forbidden')))
    return r


def test_clean_tmp_busy_lock_skips_without_launch(runner_case, capsys):
    import fcntl
    r = runner_case
    with r.LOCK.open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert r.main(['--launch', '--path', '/var/tmp']) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'lock'
    assert not r.LOG.exists() and r.subprocess.Popen.call_count == r.subprocess.run.call_count == 0


def test_clean_tmp_dry_run_previews_both_roots_without_writing_ledger(runner_case, monkeypatch):
    r = runner_case
    run = mock.Mock(side_effect=[mock.Mock(returncode=2), mock.Mock(returncode=0)])
    monkeypatch.setattr(r.subprocess, 'run', run)
    assert r.main(['--dry-run']) == 2
    commands = [call.args[0] for call in run.call_args_list]
    assert [cmd[cmd.index('--path') + 1] for cmd in commands] == ['/var/tmp', '/data/system-tmp']
    assert all(r.EXECUTOR in cmd and '--json' in cmd and '--execute' not in cmd for cmd in commands)
    assert not any(path.exists() for path in (r.LOCK, r.LOG, r.STDERR))


def test_clean_tmp_detached_child_keeps_inherited_lock(runner_case, monkeypatch, capsys):
    import fcntl
    r = runner_case
    inherited = []
    def launch(cmd, **kw):
        assert kw['start_new_session'] is True
        assert cmd[0] == '/usr/bin/timeout' and '1790' in cmd and '-I' in cmd
        fd, = kw['pass_fds']
        inherited.append(os.dup(fd))  # model the child inheriting the open file description
        return mock.Mock(pid=42)
    monkeypatch.setattr(r.subprocess, 'Popen', launch)
    try:
        assert r.main(['--launch', '--path', '/data/system-tmp']) == 0
        assert json.loads(capsys.readouterr().out)['status'] == 'triggered'
        with r.LOCK.open() as another:
            with pytest.raises(BlockingIOError):
                fcntl.flock(another, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        for fd in inherited:
            os.close(fd)
    with r.LOCK.open() as another:
        fcntl.flock(another, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_clean_tmp_cron_and_single_root_share_commands_budgets_and_ledger(runner_case, monkeypatch):
    import fcntl
    r = runner_case
    calls = []
    def run(cmd, **kw):
        calls.append(cmd)
        with r.LOCK.open() as another:
            with pytest.raises(BlockingIOError):
                fcntl.flock(another, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert kw['pass_fds'] and kw['timeout'] <= 1790
        return subprocess.CompletedProcess(cmd, 0, '{"event":"summary","status":"ok"}\n', '')
    monkeypatch.setattr(r.subprocess, 'run', run)
    assert r.main([]) == 0
    assert [c[3] for c in calls] == ['325', '1435']
    assert all('-B' in c and '--execute' in c and '--json' in c for c in calls)
    single = calls[1]
    calls.clear()
    assert r.main(['--path', '/data/system-tmp']) == 0
    assert calls == [single]
    rows = [json.loads(line) for line in r.LOG.read_text().splitlines()]
    assert sum(row['event'] == 'runner_finish' for row in rows) == 3
    assert all(row['returncode'] == 0 and 'summary' in row['output']
               for row in rows if row['event'] == 'runner_finish')


@pytest.mark.parametrize('failure', ['timeout', 'failed'])
def test_growth_failed_measurement_is_unknown_without_bytes(monkeypatch, failure):
    g = load_upkeep('storage_growth_measure')
    monkeypatch.setattr(g.os, 'lstat', lambda _: mock.Mock(st_mode=0o40700))
    fake = (mock.Mock(side_effect=subprocess.TimeoutExpired('du-stub', 0.01)) if failure == 'timeout'
            else mock.Mock(return_value=subprocess.CompletedProcess([], 1, '999', 'denied')))
    monkeypatch.setattr(g.subprocess, 'run', fake)
    row = g.measure('/stub', time.monotonic() + 1)
    assert row['status'] == ('timeout' if failure == 'timeout' else 'unknown') and 'bytes' not in row
    assert 'error' in row


def test_growth_root_migrated_splits_cursor_sessions_and_checkpoints(monkeypatch):
    g = load_upkeep('storage_growth_measure')
    root = g.ROOT_MIGRATED
    output = '\0'.join([
        '100\t' + root,
        '70\t' + root + '/agent-state/cursor/projects/mono2/sdk-agent-store/a/agents',
        '30\t' + root + '/agent-state/bb-deployment-checkpoints',
        '999\t' + root + '/agent-state/cursor/projects/mono2/sdk-agent-store/a/agents/session.json',
        '',
    ])
    monkeypatch.setattr(g, 'probe', lambda *args, **kwargs: {'status': 'ok', 'output': output, 'elapsed_seconds': 1})
    rows = g.measure_root_migrated(999)
    assert {row['root']: row['bytes'] for row in rows} == {
        g.ROOT_MIGRATED_SESSIONS: 70, g.ROOT_MIGRATED_CHECKPOINTS: 30}


def test_growth_fingerprints_assign_mono2_and_root_migrated_owners():
    g = load_upkeep('storage_growth_measure')
    rules = g.fingerprints()
    assert g.owner('/data/code/mono2/.worktrees', rules).startswith('mono2 agent worktrees')
    assert g.owner('/data/code/mono2-worktrees', rules).startswith('mono2 agent worktrees')
    assert g.owner('/data/root-migrated/agent-state/cursor/projects', rules).startswith('BB Cursor provider sessions')
    assert g.owner('/data/root-migrated/agent-state/bb-deployment-checkpoints', rules).startswith('BB deployment checkpoints')
    assert g.owner('/data/code/opencraft-workspace', rules).startswith('opencraft agent 工作区暂存')


def test_growth_discovery_measures_children_not_data_aggregate(tmp_path, monkeypatch):
    g = load_upkeep('storage_growth_measure')
    listings = {'/data': ['code', 'system-tmp', 'bb-data', 'docker'], '/data/system-tmp': ['clone', 'cache'], '/root/.bb': ['logs', 'plugins']}
    monkeypatch.setattr(g.Path, 'iterdir', lambda p: [p / name for name in listings[str(p)]])
    roots, errors = g.discover()
    assert not errors and '/data' not in roots and '/root/.bb' not in roots
    assert {'/data/code', '/data/system-tmp', '/root/.bb/plugins',
            '/var/tmp', '/root/.cache', '/data/bb-data'} <= set(roots)
    assert '/data/docker' not in roots


def test_growth_compare_top5_ownership_and_unknown_exclusion():
    g = load_upkeep('storage_growth_measure')
    rules = g.fingerprints()
    assert g.owner('/data/itfs', rules) == 'itfs'
    assert g.owner('/data/system-tmp/oc-local-smoke-123', rules) == 'opencraft'
    assert g.owner('/data/unregistered', rules) == 'unknown'
    rows = [{'root': f'/root/{n}', 'status': 'ok', 'bytes': n * g.GIB, 'owner': 'unknown'} for n in range(7)]
    before = {'ts': 100, 'rows': [{**row, 'bytes': 0} for row in rows]}
    before['rows'][6]['status'] = 'unknown'
    rows.append({'root': '/unknown-now', 'status': 'unknown', 'owner': 'unknown'})
    before['rows'].append({'root': '/unknown-now', 'status': 'ok', 'bytes': 999})
    compared, top5 = g.compare(rows, before, 100 + 43200)
    assert [row['root'] for row in top5] == [f'/root/{n}' for n in (5, 4, 3, 2, 1)]
    assert top5[0]['daily_bytes'] == 10 * g.GIB
    assert '/root/6' not in {r['root'] for r in compared}
    assert '/unknown-now' not in {r['root'] for r in compared}


def test_growth_retention_uses_sample_time_and_keeps_latest(tmp_path):
    g = load_upkeep('storage_growth_measure')
    now = 50 * 86400
    for name, age in [('expired.json', 31), ('boundary.json', 30), ('recent.json', 2), ('latest.json', 40)]:
        (tmp_path / name).write_text(json.dumps({'ts': now - age * 86400}))
    g.retain(tmp_path, now)
    assert {p.name for p in tmp_path.iterdir()} == {'boundary.json', 'recent.json', 'latest.json'}


def test_growth_main_compares_previous_persists_top5_and_alerts(tmp_path, monkeypatch):
    g = load_upkeep('storage_growth_measure')
    monkeypatch.setattr(g, 'OUT', tmp_path)
    monkeypatch.setattr(g, 'discover', lambda: (['/data/itfs', '/new'], []))
    monkeypatch.setattr(g, 'measure', lambda root, deadline: (
        {'root': root, 'status': 'ok', 'output': DOCKER_DF_STUB} if root == 'docker system df'
        else {'root': root, 'status': 'ok', 'bytes': 30 * g.GIB}))
    monkeypatch.setattr(g.time, 'time', lambda: 86401)
    (tmp_path / 'latest.json').write_text(json.dumps({'ts': 1, 'rows': [
        {'root': root, 'status': 'ok', 'bytes': 0} for root in ('/data/itfs', '/new')]}))
    assert g.main([]) == 0
    result = json.loads((tmp_path / 'latest.json').read_text())
    assert len(result['top5']) == 2 and result['unknown_count'] == 0
    assert {row['owner'] for row in result['top5']} == {'itfs', 'unknown'}
    assert [row['root'] for row in result['alerts']] == ['/data/itfs']
    assert result['interval_seconds'] == 86400
    assert next(row for row in result['rows'] if row['root'] == '/new')['growth_status'] == 'insufficient_samples'


def test_growth_overall_budget_bounds_queued_roots(tmp_path, monkeypatch):
    g = load_upkeep('storage_growth_measure')
    monkeypatch.setattr(g, 'OUT', tmp_path)
    monkeypatch.setattr(g, 'TOTAL_SECONDS', 0.05)
    monkeypatch.setattr(g, 'PER_ROOT_SECONDS', 0.02)
    monkeypatch.setattr(g, 'WORKERS', 2)
    monkeypatch.setattr(g, 'discover', lambda: ([f'/stub/{i}' for i in range(20)], []))
    monkeypatch.setattr(g.os, 'lstat', lambda _: mock.Mock(st_mode=0o40700))
    def run(cmd, **kw):
        time.sleep(kw['timeout'])
        raise subprocess.TimeoutExpired('stub', kw['timeout'])
    monkeypatch.setattr(g.subprocess, 'run', run)
    start = time.monotonic()
    assert g.main([]) == 0
    assert time.monotonic() - start < 1
    result = json.loads((tmp_path / 'latest.json').read_text())
    assert result['unknown_count'] < 24 and result['timeout_count'] > 0 and not result['comparisons']
    assert result['data_top_unknown'][0]['root'] == '/data/docker'
    assert any(row.get('error') == 'total budget exhausted' for row in result['rows'])


def test_watermark_reports_shared_launcher_lock_skip(watermark_case, monkeypatch):
    w, calls = watermark_case
    launcher = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '{"status":"lock"}\n', ''))
    monkeypatch.setattr(w.subprocess, 'run', launcher)
    assert w.trigger('/var/tmp') == 'lock'
    command = launcher.call_args.args[0]
    assert command[0:2] == ['/usr/bin/python3', '-I']
    assert command[-3:] == ['--launch', '--path', '/var/tmp']
    assert command[2].endswith('/clean_tmp_runner.py') and not calls


def test_watermark_both_disks_use_one_locked_worker(watermark_case, runner_case, monkeypatch, capsys):
    import fcntl
    w, calls = watermark_case
    r = runner_case
    monkeypatch.setattr(w, 'available', lambda _: 40 * w.GIB)
    inherited, launches = [], []
    def launch(cmd, **kw):
        launches.append(cmd)
        inherited.append(os.dup(kw['pass_fds'][0]))
        return mock.Mock(pid=42)
    monkeypatch.setattr(r.subprocess, 'Popen', launch)
    def run_runner(cmd, **kw):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            assert r.main(cmd[3:]) == 0
        return subprocess.CompletedProcess(cmd, 0, out.getvalue(), '')
    monkeypatch.setattr(w.subprocess, 'run', run_runner)
    try:
        assert w.main([]) == 0
        assert len(launches) == 1 and '--path' not in launches[0]
        output = capsys.readouterr().out
        assert 'clean-tmp /var/tmp=triggered' in output
        assert 'clean-tmp /data/system-tmp=triggered' in output
        assert '=lock' not in output
        with r.LOCK.open() as contender:
            with pytest.raises(BlockingIOError):
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        for fd in inherited:
            os.close(fd)


def test_watermark_notification_failure_preserves_cooldown(watermark_case, monkeypatch, capsys):
    w, calls = watermark_case
    monkeypatch.setattr(w, 'available', lambda _: 40 * w.GIB)
    fired = []
    monkeypatch.setattr(w, 'trigger', lambda aid: fired.append(aid) or 'triggered')
    monkeypatch.setattr(w, 'bb', mock.Mock(side_effect=subprocess.TimeoutExpired('notification-stub', 8)))
    with pytest.raises(subprocess.TimeoutExpired):
        w.main([])
    assert w.STATE.exists() and len(fired) == 5
    capsys.readouterr()
    snapshot = w.STATE.read_bytes()
    assert w.main([]) == 0
    assert capsys.readouterr().out == '' and len(fired) == 5
    assert w.STATE.read_bytes() == snapshot and w.bb.call_count == 1


def test_clean_tmp_executor_preserves_same_directory_imports_without_pycache(runner_case, tmp_path, monkeypatch):
    r = runner_case
    executor = tmp_path / 'devcloud.py'
    executor.write_text('from devcloud_tmp import value\nprint(value)\n')
    (tmp_path / 'devcloud_tmp.py').write_text('value = "executor-dependency-ok"\n')
    monkeypatch.setattr(r, 'EXECUTOR', str(executor))
    # Use only our local harmless executor stub, never the real cleanup.
    command = r.command('/var/tmp')
    # subprocess is patched by runner_case; restore just for this harmless stub.
    monkeypatch.setattr(r.subprocess, 'Popen', _REAL_STORAGE_POPEN)
    result = _REAL_STORAGE_RUN(command, capture_output=True, text=True, check=True)
    assert result.stdout == 'executor-dependency-ok\n'
    assert not (tmp_path / '__pycache__').exists()


def test_growth_plain_files_use_allocated_blocks_without_du(tmp_path, monkeypatch):
    g = load_upkeep('storage_growth_measure')
    sparse = tmp_path / 'sparse'
    with sparse.open('wb') as stream:
        stream.truncate(100 * 1024 * 1024)
    link = tmp_path / 'link'
    link.symlink_to(sparse)
    monkeypatch.setattr(g.subprocess, 'run', mock.Mock(side_effect=AssertionError('du fork for plain file')))
    for path in (sparse, link):
        row = g.measure(str(path), time.monotonic() + 1)
        assert row['status'] == 'ok' and row['bytes'] == path.lstat().st_blocks * 512
        assert row['bytes'] < sparse.stat().st_size
    assert g.subprocess.run.call_count == 0


def test_growth_discovery_defers_tmp_children_to_shared_pool(monkeypatch):
    g = load_upkeep('storage_growth_measure')
    listings = {'/data': ['code', 'system-tmp', 'bb-data', 'docker'], '/root/.bb': ['logs']}
    monkeypatch.setattr(g.Path, 'iterdir', lambda p: [p / name for name in listings[str(p)]])
    roots, _ = g.discover()
    assert '/data/system-tmp' in roots
    assert not any(root.startswith('/data/system-tmp/') for root in roots)
    assert roots.index('/data/code') < roots.index('/var/tmp')
    assert '/data/docker' not in roots
    assert len(roots) == 6


def test_growth_owner_attributes_live_bb_project_source_without_path_rule(monkeypatch):
    g = load_upkeep('storage_growth_measure')
    payload = json.dumps([{'id': 'proj_4pwk3mw92w', 'name': 'lightvela',
                           'sources': [{'path': '/data/code/lightvela'}]}])
    g.PROJECT_SOURCE_CACHE = None
    monkeypatch.setattr(g.shutil, 'which', lambda _: '/usr/bin/bb')
    monkeypatch.setattr(g.subprocess, 'run', lambda *args, **kwargs:
                        subprocess.CompletedProcess(args[0], 0, payload, ''))
    assert g.owner('/data/code/lightvela', []) == (
        'BB project lightvela (proj_4pwk3mw92w) source')
    assert g.owner('/data/code/unregistered', []) == 'unknown'


@pytest.mark.parametrize('source_owner,daily,expected', [
    ('unknown', -1, False), ('unknown', 0, False), ('unknown', 1, False),
    ('unknown', 1024 ** 3 - 1, False), ('unknown', 1024 ** 3, False),
    ('unknown', 1024 ** 3 + 1, False), ('unknown', 21 * 1024 ** 3, False),
    ('registered', -1, False), ('registered', 0, False),
    ('registered', 1024 ** 3, False), ('registered', 20 * 1024 ** 3 - 1, False),
    ('registered', 20 * 1024 ** 3, False), ('registered', 20 * 1024 ** 3 + 1, True),
])
def test_growth_alert_daily_thresholds_preserve_small_growth_in_top5(tmp_path, monkeypatch, source_owner, daily, expected):
    g = load_upkeep('storage_growth_measure')
    root = '/test/source'
    baseline = 50 * g.GIB
    monkeypatch.setattr(g, 'OUT', tmp_path)
    monkeypatch.setattr(g, 'discover', lambda: ([root], []))
    monkeypatch.setattr(g, 'fingerprints', lambda: [(root, source_owner)])
    monkeypatch.setattr(g, 'measure', lambda name, deadline: (
        {'root': name, 'status': 'ok', 'output': DOCKER_DF_STUB} if name == 'docker system df'
        else {'root': name, 'status': 'ok', 'bytes': baseline + daily}))
    monkeypatch.setattr(g.time, 'time', lambda: 86401)
    (tmp_path / 'latest.json').write_text(json.dumps({'ts': 1, 'rows': [
        {'root': root, 'status': 'ok', 'bytes': baseline}]}))
    assert g.main([]) == 0
    result = json.loads((tmp_path / 'latest.json').read_text())
    assert bool(result['alerts']) is expected
    assert next(row for row in result['comparisons'] if row['root'] == root)['daily_bytes'] == daily
    if daily > 0:
        assert result['top5'][0]['root'] == root
        assert result['top5'][0]['daily_bytes'] == daily


def test_growth_packaged_fingerprints_match_authoritative_table():
    g = load_upkeep('storage_growth_measure')
    source = (Path(__file__).resolve().parents[1] /
              '.claude/skills/devcloud-patrol/references/storage-rules.md').read_text()
    table = source.split('<!-- growth-fingerprints -->', 1)[1].split('<!-- /growth-fingerprints -->', 1)[0]
    expected = [tuple(part.strip().strip('`') for part in line.strip('|').split('|'))
                for line in table.splitlines() if line.startswith('| `')]
    assert expected and g.fingerprints() == expected


def test_growth_copied_snapshot_uses_own_fingerprints_after_workspace_changes(tmp_path, monkeypatch):
    source = Path(load_upkeep('storage_growth_measure').__file__)
    snapshot = tmp_path / 'release'
    snapshot.mkdir()
    shutil.copyfile(source, snapshot / source.name)
    (snapshot / 'storage_growth_fingerprints.md').write_text(
        '<!-- growth-fingerprints -->\n| `/test/*` | snapshot-owner |\n<!-- /growth-fingerprints -->\n')
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    decoy = workspace / 'storage-rules.md'
    decoy.write_text('<!-- growth-fingerprints -->\n| `/test/*` | workspace-owner |\n<!-- /growth-fingerprints -->\n')
    monkeypatch.chdir(workspace)
    spec = importlib.util.spec_from_file_location('growth_copied_snapshot', snapshot / source.name)
    g = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(g)
    assert g.owner('/test/path', g.fingerprints()) == 'snapshot-owner'
    decoy.write_text('changed workspace rules')
    assert g.owner('/test/path', g.fingerprints()) == 'snapshot-owner'
    decoy.unlink()
    assert g.owner('/test/path', g.fingerprints()) == 'snapshot-owner'


def test_growth_v3_parent_and_shared_cache_growth_are_observe_only(tmp_path, monkeypatch):
    g = load_upkeep('storage_growth_measure')
    roots = ['/data/bb-data', '/data/bb-data/thread-storage',
             '/root/.cache/go-build',
             '/root/.cache/golangci-lint']
    rows = [{'root': root, 'status': 'ok', 'bytes': 50 * g.GIB} for root in roots]
    monkeypatch.setattr(g, 'OUT', tmp_path)
    monkeypatch.setattr(g, 'discover', lambda: (roots, []))
    monkeypatch.setattr(g, 'collect', lambda names, deadline: rows, raising=False)
    monkeypatch.setattr(g, 'measure', lambda name, deadline: {'root': name, 'status': 'ok', 'bytes': 50 * g.GIB})
    monkeypatch.setattr(g.time, 'time', lambda: 86401)
    (tmp_path / 'latest.json').write_text(json.dumps({'ts': 1, 'rows': [
        {'root': root, 'status': 'ok', 'bytes': 0} for root in roots]}))
    assert g.main([]) == 0
    result = json.loads((tmp_path / 'latest.json').read_text())
    assert not result['alerts']
    assert len(result['top5']) == 4
    assert all(row['alert_excluded'] for row in result['comparisons'])


def test_growth_v3_large_roots_have_enough_budget_and_idle_io(monkeypatch):
    g = load_upkeep('storage_growth_measure')
    monkeypatch.setattr(g.os, 'lstat', lambda _: mock.Mock(st_mode=0o40700))
    def run(cmd, **kw):
        if kw['timeout'] < 120:
            raise subprocess.TimeoutExpired('large-root-stub', kw['timeout'])
        assert cmd[:2] == ['ionice', '-c3']
        return subprocess.CompletedProcess(cmd, 0, '12345\t/data/code\n', '')
    monkeypatch.setattr(g.subprocess, 'run', run)
    assert g.measure('/data/code', time.monotonic() + 200)['status'] == 'ok'


def test_growth_v3_thread_storage_partition_is_complete():
    g = load_upkeep('storage_growth_measure')
    base = '/data/bb-data'
    ts = base + '/thread-storage'
    records = {base: 224, ts: 220, ts + '/thr_a': 50, ts + '/thr_b': 30,
               ts + '/thr_file': 5, ts + '/leftover': 20, ts + '/plain': 7,
               ts + '/.shared-cache': 104, ts + '/.shared-cache/go-build': 80,
               ts + '/.shared-cache/golangci-lint': 20, ts + '/.shared-cache/extra': 2}
    output = ''.join(f'{size}\t{root}\0' for root, size in records.items())
    rows = {row['root']: row for row in g.split_bb_output(output, {'thr_a', 'thr_b'})}
    assert rows['bb:threads']['bytes'] == 80
    assert rows['bb:threads']['entries'] == 2
    assert rows['bb:non-thread']['bytes'] == 140
    assert rows['bb:non-thread']['entries'] == 4
    assert rows['bb:threads']['bytes'] + rows['bb:non-thread']['bytes'] == rows[ts]['bytes']
    assert set(rows) == {base, ts, 'bb:threads', 'bb:non-thread'}


def test_growth_reports_go_caches_from_their_standard_parent(monkeypatch):
    g = load_upkeep('storage_growth_measure')
    parent = '/root/.cache'
    records = {parent: 120, parent + '/go-build': 80, parent + '/golangci-lint': 20}
    output = ''.join(f'{size}\t{path}\0' for path, size in records.items())
    run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, output, ''))
    monkeypatch.setattr(g.subprocess, 'run', run)
    rows = g.measure_job(parent, time.monotonic() + 1)
    assert run.call_count == 1
    assert {row['root']: row['bytes'] for row in rows} == records
    for row in rows:
        if row['root'] != parent:
            assert row['parent'] == parent
            assert g.alert_exclusion(row['root'])
            assert g.owner(row['root'], g.fingerprints()) != 'unknown'


def test_growth_v3_docker_categories_are_numeric_and_comparable():
    g = load_upkeep('storage_growth_measure')
    data = '\n'.join(json.dumps({'Type': kind, 'Size': size}) for kind, size in [
        ('Images', '31.44GB'), ('Containers', '1.059GB'),
        ('Local Volumes', '6.829GB'), ('Build Cache', '8.558GB')])
    rows = g.split_docker_output({'root': 'docker system df', 'status': 'ok', 'output': data})
    sizes = {row['root']: row['bytes'] for row in rows}
    assert sizes == {'docker:images': 31440000000, 'docker:containers': 1059000000,
                     'docker:volumes': 6829000000, 'docker:build-cache': 8558000000}
    before = {'ts': 1, 'rows': [{**row, 'bytes': row['bytes'] - 100} for row in rows]}
    for row in rows:
        row['owner'] = 'Docker'
    compared, _ = g.compare(rows, before, 86401)
    assert len(compared) == 4 and all(row['daily_bytes'] == 100 for row in compared)


def test_growth_v3_components_alert_without_parent_or_go_cache_duplicates(tmp_path, monkeypatch):
    g = load_upkeep('storage_growth_measure')
    values = {g.BB_DATA: 102, g.BB_STORAGE: 101, g.GO_CACHE: 40,
              g.LINT_CACHE: 20, 'bb:threads': 21, 'bb:non-thread': 20 + 1 / g.GIB}
    rows = [{'root': root, 'status': 'ok', 'bytes': round(size * g.GIB)} for root, size in values.items()]
    monkeypatch.setattr(g, 'OUT', tmp_path)
    monkeypatch.setattr(g, 'discover', lambda: ([g.BB_DATA], []))
    monkeypatch.setattr(g, 'collect', lambda names, deadline: rows)
    monkeypatch.setattr(g.time, 'time', lambda: 86401)
    (tmp_path / 'latest.json').write_text(json.dumps({'ts': 1, 'rows': [
        {'root': root, 'status': 'ok', 'bytes': 0} for root in values]}))
    assert g.main([]) == 0
    data = json.loads((tmp_path / 'latest.json').read_text())
    assert {row['root'] for row in data['alerts']} == {'bb:threads', 'bb:non-thread'}
    assert {row['owner'] for row in data['alerts']} == {'BB thread directories', 'BB root non-thread entries'}
    assert {g.BB_DATA, g.BB_STORAGE, g.GO_CACHE} <= {row['root'] for row in data['top5']}


@pytest.mark.parametrize('mode', ['timeout', 'failure'])
def test_growth_v3_failed_bb_walk_never_compares_partial_components(monkeypatch, mode):
    g = load_upkeep('storage_growth_measure')
    failure = mock.Mock(side_effect=subprocess.TimeoutExpired('bb-du-stub', 1)) if mode == 'timeout' else mock.Mock(
        return_value=subprocess.CompletedProcess([], 1, '999\t/data/bb-data\0', 'permission denied'))
    monkeypatch.setattr(g.subprocess, 'run', failure)
    rows = g.measure_bb_data(time.monotonic() + 1)
    assert {row['root'] for row in rows} == set(g.BB_ROOTS)
    assert all(row['status'] == 'unknown' and 'bytes' not in row for row in rows)
    assert failure.call_count == 1


def test_growth_v3_docker_missing_or_invalid_categories_are_not_zero():
    g = load_upkeep('storage_growth_measure')
    rows = g.split_docker_output({'root': 'docker system df', 'status': 'ok',
                                  'output': json.dumps({'Type': 'Images', 'Size': '1GB'})})
    assert next(row for row in rows if row['root'] == 'docker:images')['bytes'] == 1000000000
    assert all(row['status'] == 'unknown' and 'bytes' not in row
               for row in rows if row['root'] != 'docker:images')
    broken = g.split_docker_output({'root': 'docker system df', 'status': 'ok', 'output': 'not JSON'})
    assert len(broken) == 4 and all(row['status'] == 'unknown' and 'bytes' not in row for row in broken)


def test_growth_v3_lists_unknown_data_top_roots_separately(tmp_path, monkeypatch):
    g = load_upkeep('storage_growth_measure')
    monkeypatch.setattr(g, 'OUT', tmp_path)
    monkeypatch.setattr(g, 'discover', lambda: (['/data/code', '/var/tmp'], []))
    monkeypatch.setattr(g, 'collect', lambda roots, deadline: [
        {'root': root, 'status': 'unknown', 'error': 'probe stub failed'} for root in ('/data/code', '/var/tmp')])
    assert g.main([]) == 0
    data = json.loads((tmp_path / 'latest.json').read_text())
    assert data['unknown_count'] == 2
    assert [row['root'] for row in data['data_top_unknown']] == ['/data/code']
    assert not data['comparisons']


def test_growth_v4_unknown_short_history_is_not_an_alert(tmp_path, monkeypatch):
    g = load_upkeep('storage_growth_measure')
    root = '/unregistered/source'
    monkeypatch.setattr(g, 'OUT', tmp_path)
    monkeypatch.setattr(g, 'discover', lambda: ([root], []))
    monkeypatch.setattr(g, 'collect', lambda names, deadline: [{'root': root, 'status': 'ok', 'bytes': 10 * g.GIB}])
    monkeypatch.setattr(g.time, 'time', lambda: 86401)
    (tmp_path / 'latest.json').write_text(json.dumps({'ts': 1, 'rows': [
        {'root': root, 'status': 'ok', 'bytes': 0}]}))
    assert g.main([]) == 0
    data = json.loads((tmp_path / 'latest.json').read_text())
    assert not data['alerts']
    assert data['rows'][0]['growth_status'] == 'insufficient_samples'
    assert data['rows'][0]['history_samples'] == 2
    assert data['history_sample_count'] == 2 and data['insufficient_history_count'] == 1


def test_growth_v4_new_children_enter_top5_but_not_alerts(tmp_path, monkeypatch):
    g = load_upkeep('storage_growth_measure')
    root = '/new/large-directory'
    monkeypatch.setattr(g, 'OUT', tmp_path)
    monkeypatch.setattr(g, 'discover', lambda: ([root], []))
    monkeypatch.setattr(g, 'collect', lambda names, deadline: [{'root': root, 'status': 'ok', 'bytes': 40 * g.GIB}])
    monkeypatch.setattr(g.time, 'time', lambda: 86401)
    (tmp_path / 'latest.json').write_text(json.dumps({'ts': 1, 'rows': []}))
    assert g.main([]) == 0
    data = json.loads((tmp_path / 'latest.json').read_text())
    assert data['top5'][0]['root'] == root
    assert data['top5'][0]['delta_bytes'] == 40 * g.GIB
    assert data['top5'][0]['baseline'] == 'new'
    assert not data['alerts']


def test_growth_v4_parent_roots_are_observe_only():
    g = load_upkeep('storage_growth_measure')
    assert all(g.alert_exclusion(root) for root in ('/data/code', '/data/system-tmp', '/root/.cache'))


@pytest.mark.parametrize('older,middle,current,expected,status', [
    (0, 1, 3, True, 'continuous_threshold_met'),
    (1, 2, 4, True, 'continuous_threshold_met'),
    (0, 1, 3 - 1 / 1024 ** 3, False, 'below_continuous_threshold'),
    (1, 2, 3, False, 'below_continuous_threshold'),
    (0, 0, 4, False, 'not_continuous_growth'),
    (0, 4, 3, False, 'not_continuous_growth'),
    (5, 1, 4, False, 'not_continuous_growth'),
    (4, 3, 2, False, 'not_continuous_growth'),
])
def test_growth_v4_unknown_requires_three_rising_samples_and_three_gib(tmp_path, monkeypatch, older, middle, current, expected, status):
    g = load_upkeep('storage_growth_measure')
    root = '/unregistered/persistent'
    monkeypatch.setattr(g, 'OUT', tmp_path)
    monkeypatch.setattr(g, 'discover', lambda: ([root], []))
    monkeypatch.setattr(g, 'collect', lambda names, deadline: [
        {'root': root, 'status': 'ok', 'bytes': round(current * g.GIB)}])
    monkeypatch.setattr(g.time, 'time', lambda: 172801)
    for name, ts, size in [('latest.json', 86401, middle), ('older.json', 1, older)]:
        (tmp_path / name).write_text(json.dumps({'ts': ts, 'rows': [
            {'root': root, 'status': 'ok', 'bytes': round(size * g.GIB)}]}))
    assert g.main([]) == 0
    data = json.loads((tmp_path / 'latest.json').read_text())
    assert bool(data['alerts']) is expected
    assert data['rows'][0]['history_samples'] == 3
    assert data['rows'][0]['growth_status'] == status
    assert data['rows'][0]['growth_total_bytes'] == round(current * g.GIB) - round(older * g.GIB)


def test_growth_v4_history_deduplicates_latest_and_selects_by_sample_time(tmp_path):
    g = load_upkeep('storage_growth_measure')
    for name, ts, size in [('a.json', 200, 1), ('latest.json', 200, 2),
                           ('z.json', 100, 0), ('future.json', 400, 99)]:
        (tmp_path / name).write_text(json.dumps({'ts': ts, 'rows': [{'bytes': size}]}))
    history = g.load_history(tmp_path, 300)
    assert [sample['ts'] for sample in history] == [200, 100]
    assert history[0]['rows'][0]['bytes'] == 2


@pytest.mark.parametrize('middle', [None, {'status': 'unknown', 'error': 'timeout'}])
def test_growth_v4_unknown_gap_does_not_backfill_older_samples(middle):
    g = load_upkeep('storage_growth_measure')
    root = '/unregistered/root'
    row = {'root': root, 'owner': 'unknown', 'status': 'ok', 'bytes': 5 * g.GIB, 'alert_excluded': None}
    history = [{'ts': 2, 'rows': [] if middle is None else [{'root': root, **middle}]},
               {'ts': 1, 'rows': [{'root': root, 'status': 'ok', 'bytes': 0}]}]
    g.assess_growth([row], history)
    assert row['growth_status'] == 'insufficient_samples' and row['history_samples'] == 1
    assert row['growth_total_bytes'] is None


def test_growth_v4_registered_new_child_is_top5_only(tmp_path, monkeypatch):
    g = load_upkeep('storage_growth_measure')
    root = '/registered/new-directory'
    monkeypatch.setattr(g, 'OUT', tmp_path)
    monkeypatch.setattr(g, 'discover', lambda: ([root], []))
    monkeypatch.setattr(g, 'fingerprints', lambda: [(root, 'registered')])
    monkeypatch.setattr(g, 'collect', lambda names, deadline: [{'root': root, 'status': 'ok', 'bytes': 40 * g.GIB}])
    monkeypatch.setattr(g.time, 'time', lambda: 86401)
    (tmp_path / 'latest.json').write_text(json.dumps({'ts': 1, 'rows': []}))
    assert g.main([]) == 0
    data = json.loads((tmp_path / 'latest.json').read_text())
    assert data['top5'][0]['daily_bytes'] == 40 * g.GIB and data['top5'][0]['baseline'] == 'new'
    assert not data['alerts']


def test_growth_v4_cache_measurements_share_one_physical_walk(monkeypatch):
    g = load_upkeep('storage_growth_measure')
    root = '/root/.cache'
    output = f'150\t{root}/child with space\0' + f'140\t{root}/child with space/nested\0' + f'46\t{root}/file\0' + f'200\t{root}\0'
    calls = []
    def run(cmd, **kw):
        calls.append(cmd)
        assert cmd[:2] == ['ionice', '-c3']
        assert '--max-depth=1' in cmd and '--null' in cmd
        return subprocess.CompletedProcess(cmd, 0, output, '')
    monkeypatch.setattr(g.subprocess, 'run', run)
    rows = g.measure_job(root, time.monotonic() + 1)
    assert len(calls) == 1
    assert {row['root']: row['bytes'] for row in rows} == {root: 200, root + '/child with space': 150, root + '/file': 46}


@pytest.fixture
def growth_code_tree(tmp_path, monkeypatch):
    """Map code discovery and stat calls into a fixture while retaining metric paths."""
    g = load_upkeep('storage_growth_measure')
    code = Path('/data/code')
    tmp = Path('/data/system-tmp')
    local = tmp_path / 'code'
    local.mkdir()
    (tmp_path / 'system-tmp').mkdir()

    def mapped(path):
        path = Path(path)
        if path.is_relative_to(tmp):
            return tmp_path / 'system-tmp' / path.relative_to(tmp)
        return local / path.relative_to(code) if path.is_relative_to(code) else path

    class FixturePath(type(Path())):
        def iterdir(self):
            if self.is_relative_to(code) or self.is_relative_to(tmp):
                return iter(self / child.name for child in mapped(self).iterdir())
            return super().iterdir()

        def stat(self, *, follow_symlinks=True):
            return mapped(self).stat(follow_symlinks=follow_symlinks)

    monkeypatch.setattr(g, 'Path', FixturePath)
    filesystem = mock.Mock(wraps=os)
    filesystem.environ = os.environ
    filesystem.lstat.side_effect = lambda path: mapped(path).lstat()
    filesystem.path = mock.Mock(wraps=os.path)
    filesystem.path.isdir.side_effect = lambda path: mapped(path).is_dir()
    monkeypatch.setattr(g, 'os', filesystem)
    return g, local


@pytest.mark.parametrize('root', ['/data/code', '/data/system-tmp'])
def test_growth_child_timeout_isolated_and_fingerprint_starts_first(monkeypatch, growth_code_tree, root):
    g, local = growth_code_tree
    local = local.parent / Path(root).name
    (local / 'fast').mkdir()
    (local / 'slow').mkdir()
    (local / 'file').touch()
    monkeypatch.setattr(g, 'fingerprints', lambda: [(root + '/slow', 'slow owner')])
    monkeypatch.setattr(g, 'WORKERS', 1)
    measure = mock.Mock(side_effect=lambda path, deadline:
                        {'root': path, 'status': 'timeout', 'error': f'du timeout: {path}'}
                        if path.endswith('/slow') else
                        {'root': path, 'status': 'ok', 'bytes': 12, 'elapsed_seconds': 1})
    monkeypatch.setattr(g, 'measure', measure)
    rows = g.measure_job(root, time.monotonic() + 10)
    by_root = {row['root']: row for row in rows}
    assert measure.call_args_list[0].args[0] == root + '/slow'
    assert by_root[root]['status'] == 'partial'
    assert by_root[root]['bytes'] == 24 + local.stat().st_blocks * 512
    assert by_root[root]['incomplete_children'] == [root + '/slow']
    assert by_root[root + '/slow']['status'] == 'timeout'


def test_growth_probe_timeout_is_reported_separately(monkeypatch):
    g = load_upkeep('storage_growth_measure')
    monkeypatch.setattr(g.subprocess, 'run', lambda *a, **kw: (_ for _ in ()).throw(
        subprocess.TimeoutExpired(a[0], kw['timeout'])))
    row = g.probe('/data/code/slow', ['du', '-sx', '--', '/data/code/slow'], time.monotonic() + 10)
    assert row == {'root': '/data/code/slow', 'status': 'timeout',
                   'error': 'du timeout: /data/code/slow', 'elapsed_seconds': row['elapsed_seconds']}


def test_growth_v4_first_sample_marks_new_top5_without_inventing_daily_rate():
    g = load_upkeep('storage_growth_measure')
    rows = [{'root': '/new', 'owner': 'unknown', 'status': 'ok', 'bytes': 10}]
    compared, top = g.compare(rows, {}, 100)
    assert top[0]['baseline'] == 'new' and top[0]['delta_bytes'] == 10
    assert top[0]['daily_bytes'] is None


@pytest.mark.parametrize('stderr,stdout,expected', [
    ("du: cannot access '/data/system-tmp/gone': No such file or directory\n", '12345\t/data/system-tmp\n', 'ok'),
    ("du: cannot access '/data/system-tmp/gone': No such file or directory\ndu: cannot read directory '/data/system-tmp/private': Permission denied\n", '12345\t/data/system-tmp\n', 'unknown'),
    ("du: cannot access '/data/system-tmp/gone': No such file or directory\n", '', 'unknown'),
])
def test_growth_v5_du_vanished_requires_valid_total_and_only_vanished_errors(monkeypatch, stderr, stdout, expected):
    g = load_upkeep('storage_growth_measure')
    monkeypatch.setattr(g.os, 'lstat', lambda _: mock.Mock(st_mode=0o40700))
    monkeypatch.setattr(g.subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess([], 1, stdout, stderr))
    row = g.measure('/data/system-tmp', time.monotonic() + 1)
    assert row['status'] == expected
    if expected == 'ok':
        assert row['bytes'] == 12345 and row['vanished'] == 1
        assert row['vanished_examples'] == [stderr.strip()]
    else:
        assert 'bytes' not in row


def test_growth_v5_vanished_count_keeps_at_most_five_examples(monkeypatch):
    g = load_upkeep('storage_growth_measure')
    lines = [f"du: cannot access '/data/system-tmp/gone-{i}': No such file or directory" for i in range(7)]
    def run(cmd, **kw):
        assert kw['env']['LC_ALL'] == 'C'
        return subprocess.CompletedProcess(cmd, 1, '12345\t/data/system-tmp\n', '\n'.join(lines) + '\n')
    monkeypatch.setattr(g.os, 'lstat', lambda _: mock.Mock(st_mode=0o40700))
    monkeypatch.setattr(g.subprocess, 'run', run)
    row = g.measure('/data/system-tmp', time.monotonic() + 1)
    assert row['status'] == 'ok' and row['vanished'] == 7
    assert row['vanished_examples'] == lines[:5]


def test_growth_v5_null_du_preserves_vanished_on_scan_parent(monkeypatch):
    g = load_upkeep('storage_growth_measure')
    root = '/root/.cache'
    output = f'50\t{root}/child\0' + f'54\t{root}\0'
    error = f"du: cannot read directory '{root}/gone': No such file or directory\n"
    monkeypatch.setattr(g.subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess([], 1, output, error))
    rows = g.measure_job(root, time.monotonic() + 1)
    parent = next(row for row in rows if row['root'] == root)
    child = next(row for row in rows if row['root'] != root)
    assert parent['status'] == 'ok' and parent['bytes'] == 54 and parent['vanished'] == 1
    assert child['status'] == 'ok' and child['bytes'] == 50


def test_growth_v5_bb_partition_keeps_vanished_once(monkeypatch):
    g = load_upkeep('storage_growth_measure')
    records = {g.BB_DATA: 32, g.BB_STORAGE: 28, g.BB_STORAGE + '/.shared-cache': 16,
               g.BB_STORAGE + '/thr_a': 8,
               g.BB_STORAGE + '/leftover': 4}
    output = ''.join(f'{size}\t{path}\0' for path, size in records.items())
    error = f"du: cannot access '{g.BB_STORAGE}/gone': No such file or directory\n"
    monkeypatch.setattr(g.subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess([], 1, output, error))
    entries = mock.MagicMock()
    entry = mock.Mock(); entry.name = 'thr_a'; entry.is_dir.return_value = True
    entries.__enter__.return_value = iter([entry])
    monkeypatch.setattr(g.os, 'scandir', lambda _: entries)
    rows = g.measure_job(g.BB_DATA, time.monotonic() + 1)
    assert len(rows) == 4 and all(row['status'] == 'ok' for row in rows)
    assert next(row for row in rows if row['root'] == g.BB_DATA)['vanished'] == 1
    assert sum(row.get('vanished', 0) for row in rows) == 1


@pytest.mark.parametrize('stdout,stderr,returncode', [
    ('123\t/data/system-tmp/child\n', "du: cannot access '/gone': No such file or directory\n", 1),
    ('bad\t/data/system-tmp\n', "du: cannot access '/gone': No such file or directory\n", 1),
    ('-1\t/data/system-tmp\n', "du: cannot access '/gone': No such file or directory\n", 1),
    ('123\t/data/system-tmp\n', "du: cannot access '/gone': No such file or directory\ndu: error reading '/broken': Input/output error\n", 1),
    ('123\t/data/system-tmp\n', '', 1),
    ('123\t/data/system-tmp\n', "ionice: failed to execute du: No such file or directory\n", 1),
    ('123\t/data/system-tmp\n', "du: cannot access '/gone': No such file or directory\n", -15),
])
def test_growth_v5_other_du_failures_stay_unknown(monkeypatch, stdout, stderr, returncode):
    g = load_upkeep('storage_growth_measure')
    monkeypatch.setattr(g.os, 'lstat', lambda _: mock.Mock(st_mode=0o40700))
    monkeypatch.setattr(g.subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess([], returncode, stdout, stderr))
    row = g.measure('/data/system-tmp', time.monotonic() + 1)
    assert row['status'] == 'unknown' and 'bytes' not in row and 'vanished' not in row


def test_growth_v5_missing_child_total_does_not_discard_code_siblings(monkeypatch, growth_code_tree):
    g, local = growth_code_tree
    for name in ('broken', 'good'):
        (local / name).mkdir()
    broken, good = '/data/code/broken', '/data/code/good'

    def run(cmd, **kwargs):
        root = cmd[-1]
        error = f"du: cannot access '{root}/gone': No such file or directory\n"
        assert root in (broken, good)
        output = f'50\t{good}\n' if root == good else f'999\t{broken}/nested\n'
        return subprocess.CompletedProcess(cmd, 1, output, error)

    monkeypatch.setattr(g.subprocess, 'run', run)
    rows = {row['root']: row for row in g.measure_job('/data/code', time.monotonic() + 1)}
    assert rows['/data/code']['status'] == 'partial'
    assert rows['/data/code']['bytes'] == 50 + local.stat().st_blocks * 512
    assert rows[broken]['status'] == 'unknown' and 'bytes' not in rows[broken]
    assert rows[good]['status'] == 'ok' and rows[good]['bytes'] == 50 and rows[good]['vanished'] == 1


def test_pnpm_discovery_dedupes_aliases_and_prunes_configured_root(pnpm_case, monkeypatch):
    p, store, root = pnpm_case
    default = p.Path.home() / '.local/share/pnpm/store'
    default.parent.mkdir(parents=True)
    default.symlink_to(store.parent)
    other = root / 'second store'
    other.mkdir()
    config = root / '.npmrc'
    config.write_text('store-dir="second store"\n')
    monkeypatch.setattr(p, 'discovery_paths', lambda failures: [config])
    assert p.discover_roots() == ([str(other), str(store.parent)], [])
    assert p.main(['--execute', '--root', str(default), '--state-dir', str(root / 'log')]) == 0
    assert not (store / 'cached').exists()


def test_pnpm_rejects_symlinked_content_root(pnpm_case):
    p, store, root = pnpm_case
    (store / 'files').rmdir()
    (store / 'files').symlink_to(root)
    assert p.main(['--execute', '--state-dir', str(root / 'log')]) == 0
    assert (store / 'cached').exists()


def test_growth_migrated_components_alert_without_parent(tmp_path, monkeypatch):
    g = load_upkeep('storage_growth_measure')
    root = g.ROOT_STORAGE
    leaf = root + '/root/.local/share/cursor-agent/versions'
    omitted = leaf + '/old'
    output = f'1\t{omitted}\0{5*g.GIB}\t{leaf}\0{8*g.GIB}\t{root}\0'
    monkeypatch.setattr(g, 'probe', lambda *args: {'status': 'ok', 'output': output, 'elapsed_seconds': 1})
    rows = g.measure_job(root, 10)
    assert {r['root'] for r in rows} == {root, leaf}
    for row in rows:
        row['owner'] = g.owner(row['root'], g.fingerprints())
        row['alert_excluded'] = g.alert_exclusion(row['root'])
    assert rows[0]['owner'] == 'agent-cli-updates 更新器'
    def sample(i):
        return {'ts': i * 86400, 'rows': [{'root': r['root'], 'status': 'ok', 'bytes': i * g.GIB}
                                         for r in rows]}
    g.assess_growth(rows, [sample(2), sample(1)])
    comparisons, _ = g.compare(rows, sample(2), 3 * 86400)
    assert [r['root'] for r in comparisons if g.is_alert(r)] == [leaf]


def test_pnpm_physical_inventory_discovers_cli_only_store_but_not_nested_format(pnpm_case, monkeypatch, request):
    p, store, root = pnpm_case
    standalone = root / 'cli-only' / 'v3'
    nested = store / 'v3'
    incomplete = root / 'unrelated' / 'v3'
    for path in (standalone.parent, nested):
        request.addfinalizer(lambda directory=path: shutil.rmtree(directory, ignore_errors=True))
    for path in (standalone, nested):
        for bucket in p.CAS_BUCKETS:
            (path / 'files' / bucket).mkdir(parents=True)
        (path / 'files' / '00' / ('a' * 126)).touch()
    (incomplete / 'files' / '00').mkdir(parents=True)
    (incomplete / 'files' / 'ff').mkdir()
    monkeypatch.setattr(p, 'discovery_paths', lambda failures: [standalone, nested, incomplete])
    assert p.discover_roots() == ([str(standalone.parent), str(store.parent)], [])


def test_pnpm_inventory_only_tolerates_vanished_entries():
    p = load_upkeep('pnpm_store_prune')
    vanished = b"/usr/bin/find: '/data/disappeared': No such file or directory\n"
    denied = b"/usr/bin/find: '/data/not-readable': Permission denied\n"
    assert p.local.vanished_only(vanished)
    assert not p.local.vanished_only(vanished + denied)
    assert not p.local.vanished_only(b'')


def test_growth_every_fingerprint_matches_an_owned_latest_metric(tmp_path, monkeypatch, growth_code_tree):
    g, local = growth_code_tree
    # A fixture host with all optional producers present. Paths are independent
    # of the fingerprint table, so a typo or an unmeasured layout fails here.
    listings = {
        '/data': ['code', 'bb-data', 'bb-archives', 'codex', 'itfs', '.pnpm-store', 'system-tmp',
                  'root-migrated', 'root-storage-20260912', 'opencraft-cd'],
        '/root/.bb': ['logs'],
        '/data/system-tmp': ['oc-local-smoke-fixture', 'saiens_bundle-fixture',
                             'saienscreditsystemrails_fixture', 'fast-feedback-rules-followup_fixture',
                             'scan-preview-drag-experiment_fixture'],
    }
    for path in ('mono2/.worktrees', 'mono2/unrelated', 'opencraft', 'opencraft-workspace',
                 'opencraft-wt', 'mono2-worktrees'):
        (local / path).mkdir(parents=True)
    fixture_iterdir = g.Path.iterdir
    monkeypatch.setattr(g.Path, 'iterdir', lambda p: [p / n for n in listings[str(p)]]
                        if str(p) in listings else fixture_iterdir(p))
    monkeypatch.setattr(g, 'OUT', tmp_path)
    direct = {
        '/data/root-storage-20260912': ['root/.local/share/pnpm/store', 'root/.local/share/cursor-agent/versions'],
        '/data/root-migrated': ['agent-state/cursor/projects/mono2/sdk-agent-store/a/agents',
                                'agent-state/bb-deployment-checkpoints'],
        '/data/bb-data': ['thread-storage'],
        '/root/.cache': ['go-build', 'golangci-lint', 'bb-ci'],
    }

    def probe(root, command, deadline):
        depth = next(int(arg.split('=')[1]) for arg in command if arg.startswith('--max-depth='))
        sizes = [f'100\t{root}\0'] + [
            f'10\t{root}/{suffix}\0' for suffix in direct.get(root, []) if len(suffix.split('/')) <= depth]
        return {'status': 'ok', 'output': ''.join(sizes), 'elapsed_seconds': 1}

    monkeypatch.setattr(g, 'probe', probe)
    monkeypatch.setattr(g.os, 'scandir', lambda _: contextlib.nullcontext([]))
    monkeypatch.setattr(g, 'measure', lambda root, deadline:
                        {'root': root, 'status': 'ok', 'output': DOCKER_DF_STUB}
                        if root == 'docker system df' else {'root': root, 'status': 'ok', 'bytes': 10})
    assert g.main([]) == 0
    latest = json.loads((tmp_path / 'latest.json').read_text())
    assert latest['fingerprint_coverage'] == {'missing_exact': [], 'unmatched_globs': []}
    rows = {row['root']: row for row in latest['rows']}
    assert rows['/data/opencraft-cd']['owner'] == 'opencraft Vela 复刻演练环境'
    assert rows['/data/bb-archives']['owner'] == 'devcloud 存储维护的本地 git bundle 归档'
    assert rows['/data/code/opencraft-wt']['bytes'] == 10
    assert rows['/data/code/opencraft-wt']['owner'] == 'opencraft linked worktrees（linked/clone sweep）'
    assert rows['/data/code/mono2/.worktrees']['bytes'] == 10
    assert rows['/data/code/mono2/.worktrees']['owner'].startswith('mono2 agent worktrees')
    assert rows['/data/code/mono2']['alert_excluded']
    assert rows['/data/code']['bytes'] == 50 + local.stat().st_blocks * 512
    assert '/data/code/mono2/unrelated' not in rows


def test_growth_fingerprint_coverage_distinguishes_missing_paths_and_globs():
    g = load_upkeep('storage_growth_measure')
    rules = [('/a/*', 'broad'), ('/a/child', 'shadowed'), ('/typo', 'missing'), ('/tmp/job-*', 'optional')]
    assert g.fingerprint_coverage([{'root': '/a/child'}], rules) == {
        'missing_exact': ['/a/child', '/typo'], 'unmatched_globs': ['/tmp/job-*']}


@pytest.fixture
def cursor_sweep(tmp_path):
    """A local ACP history, a BB identity mapping, and Cursor's SQLite catalog."""
    import hashlib
    import sqlite3

    if os.geteuid() != 0 or not Path('/proc/self/mountinfo').is_file():
        pytest.skip('Cursor process probes require root on Linux')
    node = shutil.which('node')
    if not node or subprocess.run(
            [node, '--disable-warning=ExperimentalWarning', '-e', 'require("node:sqlite")'],
            capture_output=True).returncode:
        pytest.skip('Cursor SDK requires Node with node:sqlite')
    entry = Path(__file__).resolve().parents[1] / (
        '.claude/skills/devcloud-storage-upkeep/scripts/cursor_session_sweep.mjs')
    root = tmp_path / 'projects'
    workspace = str(tmp_path / 'worktree')
    state = root / 'project' / 'sdk-agent-store' / hashlib.md5(workspace.encode()).hexdigest()
    index = state / 'index.db'
    acp = tmp_path / 'sessions'
    (acp / 'project').mkdir(parents=True)
    bb = tmp_path / 'bb.db'
    old = time.time() - 20 * 86400
    date = '2000-01-01T00:00:00.000Z'
    (state / 'agents').mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(index)) as db, db:
        db.executescript('''
            CREATE TABLE agents (agent_id TEXT PRIMARY KEY, workspace_ref TEXT, status TEXT,
                active_run_id TEXT, created_at TEXT, updated_at TEXT);
            CREATE TABLE runs (run_id TEXT PRIMARY KEY, agent_id TEXT, status TEXT,
                created_at TEXT, updated_at TEXT);
            CREATE TABLE run_events (run_id TEXT, created_at TEXT);
        ''')
    with contextlib.closing(sqlite3.connect(bb)) as db, db:
        db.executescript('''
            CREATE TABLE threads (id TEXT, provider_id TEXT, status TEXT, archived_at INTEGER,
                updated_at INTEGER, status_changed_at INTEGER, deleted_at INTEGER);
            CREATE TABLE events (thread_id TEXT, type TEXT, scope_kind TEXT, provider_thread_id TEXT);
            CREATE TABLE queued_thread_messages (thread_id TEXT);
            CREATE TABLE pending_interactions (thread_id TEXT, resolved_at INTEGER);
        ''')

    def add(number, status='idle', archived=None, updated=None, mapped=True, run_status='FINISHED'):
        agent = f'agent-00000000-0000-4000-8000-{number:012d}'
        session = f'10000000-0000-4000-8000-{number:012d}'
        run = f'run-{number}'
        token = hashlib.sha256(agent.encode()).hexdigest()
        directory = state / 'agents' / ('agent-' + token)
        directory.mkdir()
        (directory / 'store.db').write_bytes(b'checkpoint')
        owner = state / 'acp-run-owners' / token
        owner.mkdir(parents=True)
        (owner / 'lock.db').touch()
        (owner / 'run.json').write_text(json.dumps({'agentId': agent, 'runId': run}))
        history = acp / 'project' / (session + '.jsonl')
        history.write_text(json.dumps({'type': 'session_checkpoint', 'cwd': workspace,
            'sdkSessionId': agent, 'sessionId': session, 'checkpointId': agent}) + '\n')
        for item in [directory, owner, history, *directory.iterdir(), *owner.iterdir()]:
            os.utime(item, (old, old))
        with contextlib.closing(sqlite3.connect(index)) as db, db:
            db.execute('INSERT INTO agents VALUES (?,?,?,?,?,?)', (agent, workspace, 'IDLE', None, date, date))
            db.execute('INSERT INTO runs VALUES (?,?,?,?,?)', (run, agent, run_status, date, date))
            db.execute('INSERT INTO run_events VALUES (?,?)', (run, date))
        if mapped:
            updated = int(old * 1000) if updated is None else updated
            with contextlib.closing(sqlite3.connect(bb)) as db, db:
                db.execute('INSERT INTO threads VALUES (?,?,?,?,?,?,?)',
                           ('thr_' + str(number), 'acp-cursor-sdk', status, archived, updated, updated, None))
                db.execute('INSERT INTO events VALUES (?,?,?,?)',
                           ('thr_' + str(number), 'thread/identity', 'thread', session))
        return agent, directory, owner, history

    def sweep(*args, expected=0):
        result = subprocess.run([node, '--disable-warning=ExperimentalWarning', str(entry), '--root',
            str(root), '--acp', str(acp), '--bb-db', str(bb), *args], text=True, capture_output=True, timeout=30)
        assert result.returncode == expected, result.stdout + result.stderr
        return json.loads(result.stdout)

    return add, sweep, index, bb


def test_cursor_sweep_requires_exact_old_inactive_ownership_and_no_process_reference(cursor_sweep):
    add, sweep, _, _ = cursor_sweep
    eligible, directory, _, _ = add(1)
    archived, _, _, _ = add(2, archived=1, updated=int(time.time() * 1000))
    add(3, mapped=False)
    add(4, status='active')
    add(5, updated=int(time.time() * 1000))
    add(6, run_status='RUNNING')
    _, _, recent_owner, _ = add(7)
    os.utime(recent_owner / 'run.json', None)
    _, _, _, recent_history = add(8)
    os.utime(recent_history, None)
    _, checked, _, _ = add(9)
    with checked.joinpath('store.db').open('rb'):
        report = sweep()
    assert {item['agent_id'] for item in report['candidates']} == {eligible, archived}, report
    assert report['kept'] == {
        'BB identity unknown': 1, 'BB thread busy': 1, 'recent BB thread': 1,
        'SDK run busy': 1, 'recent session files': 1, 'recent ACP history': 1,
        'live cwd or file descriptor': 1,
    }
    assert directory.joinpath('store.db').read_bytes() == b'checkpoint'
    assert report['removed'] == []


@pytest.fixture
def cursor_sweep_sdk(tmp_path):
    sdk = tmp_path / 'sdk'
    code = sdk / 'dist' / 'cjs'
    code.mkdir(parents=True)
    (sdk / 'package.json').write_text('{"name":"@cursor/sdk","version":"fake"}')
    (code / 'sqlite.js').write_text('''
        const { DatabaseSync } = require('node:sqlite');
        const { join } = require('node:path');
        exports.SqliteLocalAgentStore = {async open({stateRoot}) {
            const db = new DatabaseSync(join(stateRoot, 'index.db'));
            return {dispose: () => db.close(), agents: {delete({filter}) {
                db.prepare('DELETE FROM agents WHERE agent_id=?').run(filter.agentIds[0]);
            }}, checkpoints: {db, stateRoot}, runEvents: {delete({filter}) {
                for (const id of filter.runIds) db.prepare('DELETE FROM run_events WHERE run_id=?').run(id);
            }}};
        }};
    ''')
    (code / 'index.js').write_text('''
        const { createHash } = require('node:crypto');
        const { existsSync, rmSync, unlinkSync } = require('node:fs');
        const { join } = require('node:path');
        exports.Agent = {async delete(id, {store}) {
            const {db, stateRoot} = store.checkpoints;
            const run = db.prepare('SELECT run_id FROM runs WHERE agent_id=?').get(id);
            if (run && db.prepare('SELECT 1 FROM run_events WHERE run_id=?').get(run.run_id)) {
                throw new Error('run events must be removed before the run');
            }
            db.prepare('DELETE FROM runs WHERE agent_id=?').run(id);
            const fault = join(__dirname, 'fail-once');
            if (existsSync(fault)) {
                unlinkSync(fault);
                throw new Error('interrupted after run index deletion');
            }
            const hash = createHash('sha256').update(id).digest('hex');
            rmSync(join(stateRoot, 'agents', 'agent-' + hash), {recursive: true});
            await store.agents.delete({filter: {agentIds: [id]}});
        }};
    ''')
    return sdk, code


def cursor_checkpoint_archive(tmp_path, agent, history, *, misbound=False, recent=False):
    import hashlib
    import sqlite3

    row = json.loads(history.read_text())
    workspace = row['cwd']
    checkpoint = f'checkpoint:{agent}:20000000-0000-4000-8000-000000000000'
    row.update(sdkSessionId=checkpoint, checkpointId=checkpoint)
    history.write_text(json.dumps(row) + '\n')
    old = time.time() - 20 * 86400
    os.utime(history, (old, old))
    filename = hashlib.sha256(json.dumps([workspace, agent], separators=(',', ':')).encode()).hexdigest()
    root = tmp_path / 'checkpoints'
    root.mkdir(exist_ok=True)
    archive = root / (filename + '.db')
    with contextlib.closing(sqlite3.connect(archive)) as db, db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('CREATE TABLE snapshots (id TEXT, agent TEXT)')
        db.execute('INSERT INTO snapshots VALUES (?,?)',
                   (checkpoint, json.dumps({'agentId': agent, 'cwd': '/elsewhere' if misbound else workspace})))
    if not recent:
        os.utime(archive, (old, old))
    return archive


def test_cursor_sweep_sdk_delete_and_owner_receipt_are_scoped_and_retryable(
        cursor_sweep, cursor_sweep_sdk, tmp_path):
    import sqlite3

    add, sweep, index, _ = cursor_sweep
    agent, directory, owner, history = add(1)
    archive = cursor_checkpoint_archive(tmp_path, agent, history)
    unrelated, protected, _, _ = add(2, mapped=False)
    sdk, code = cursor_sweep_sdk
    plan = tmp_path / 'reviewed.json'
    preview = sweep()
    assert [item['agent_id'] for item in preview['archive_candidates']] == [agent]
    plan.write_text(json.dumps(preview))
    extra, added, _, _ = add(3)
    (code / 'fail-once').touch()
    options = ('--execute', '--sdk', str(sdk), '--reviewed-preview', str(plan))
    failure = sweep(*options, expected=1)
    assert not failure['complete'] and not failure['removed']
    assert directory.exists() and owner.exists() and archive.exists()
    with contextlib.closing(sqlite3.connect(index)) as db, db:
        assert db.execute("SELECT 1 FROM run_events WHERE run_id='run-1'").fetchall() == []
    report = sweep(*options)
    assert [item['agent_id'] for item in report['removed']] == [agent], report
    assert [item['agent_id'] for item in report['archive_removed']] == [agent], report
    assert report['kept']['outside reviewed preview'] == 1
    assert added.joinpath('store.db').is_file()
    assert not directory.exists() and not owner.exists() and not archive.exists() and history.exists()
    assert protected.joinpath('store.db').is_file()
    with contextlib.closing(sqlite3.connect(index)) as db, db:
        assert db.execute('SELECT agent_id FROM agents').fetchall() == [(unrelated,), (extra,)]
        assert db.execute('SELECT run_id FROM runs').fetchall() == [('run-2',), ('run-3',)]
        assert db.execute('SELECT run_id FROM run_events').fetchall() == [('run-2',), ('run-3',)]
    assert sweep(*options)['removed'] == []


def test_cursor_sweep_expires_orphan_archives_and_preserves_live_or_unproven_ones(
        cursor_sweep, cursor_sweep_sdk, tmp_path):
    import sqlite3

    add, sweep, index, _ = cursor_sweep
    sdk, _ = cursor_sweep_sdk

    def add_archive(number, *, status='idle', recent=False, misbound=False, source_files=False):
        agent, directory, owner, history = add(number, status=status, archived=1)
        archive = cursor_checkpoint_archive(tmp_path, agent, history, recent=recent, misbound=misbound)
        with contextlib.closing(sqlite3.connect(index)) as db, db:
            db.execute('DELETE FROM agents WHERE agent_id=?', (agent,))
            db.execute('DELETE FROM runs WHERE agent_id=?', (agent,))
        if not source_files:
            shutil.rmtree(directory)
            shutil.rmtree(owner)
        return agent, archive

    expired, removable = add_archive(1)
    _, live = add_archive(2)
    _, recent = add_archive(3, recent=True)
    _, misbound = add_archive(4, misbound=True)
    _, busy = add_archive(5, status='active')
    _, remaining_source = add_archive(6, source_files=True)
    unrelated = tmp_path / 'checkpoints' / ('b' * 64 + '.db')
    unrelated.write_bytes(b'unattributed archive')
    with live.open('rb'):
        report = sweep('--execute', '--sdk', str(sdk))
    assert report['archive_examined'] == 7
    assert [item['agent_id'] for item in report['archive_removed']] == [expired], report
    assert report['removed_bytes'] == report['archive_removed'][0]['bytes'] > 0
    assert report['kept']['live checkpoint archive or SDK source reference'] == 1
    assert report['kept']['checkpoint archive source files retained'] == 1
    assert report['kept']['checkpoint archive identity disagrees with ACP'] == 1
    assert not removable.exists()
    assert not list(removable.parent.glob(removable.name + '-*'))
    assert all(path.exists() for path in [live, recent, misbound, busy, remaining_source, unrelated])


def test_opencraft_growth_owner_names_the_owner_tool():
    g = load_upkeep('storage_growth_measure')
    assert g.owner('/data/code/opencraft', g.fingerprints()) == (
        'opencraft（owner maintenance:local-runtime；mole-linux 每日调度）')
    assert g.owner('/data/code/opencraft-other', g.fingerprints()) == 'unknown'


def test_opencraft_owner_runner_preview_apply_and_failure(tmp_path, monkeypatch):
    runner = load_upkeep('opencraft_local_runtime')
    assert runner.NODE_BIN == '/root/.nvm/versions/node/v26.7.0/bin'
    repo = tmp_path / 'opencraft'
    repo.mkdir()
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    receipt = tmp_path / 'receipt.json'
    npm = bin_dir / 'npm'
    npm.write_text('#!' + shutil.which('python3') + '\n' +
                   'import json, os, pathlib, sys\n' +
                   'pathlib.Path(os.environ["RECEIPT"]).write_text(json.dumps(' +
                   '{"cwd": os.getcwd(), "argv": sys.argv[1:], "env": dict(os.environ)}))\n' +
                   'sys.exit(int(os.environ.get("NPM_EXIT", "0")))\n')
    npm.chmod(0o755)
    monkeypatch.setattr(runner, 'REPO', repo)
    monkeypatch.setattr(runner, 'NODE_BIN', str(bin_dir))
    monkeypatch.setenv('RECEIPT', str(receipt))
    monkeypatch.setenv('OPENCRAFT_LOCAL_RUNTIME_ROOTS', '/wrong')
    monkeypatch.setenv('OPENCRAFT_LOCAL_RUNTIME_PROC_ROOT', '/fake-proc')
    monkeypatch.setenv('OPENCRAFT_LOCAL_RUNTIME_PROTECTED_ROOTS', '/extra-protection')
    for args, suffix in [([], []), (['--apply'], ['--', '--apply'])]:
        assert runner.main(args) == 0
        row = json.loads(receipt.read_text())
        assert row['cwd'] == str(repo)
        assert row['argv'] == ['run', 'maintenance:local-runtime'] + suffix
        assert row['env']['OPENCRAFT_LOCAL_RUNTIME_ROOTS'] == f'{repo}/.local,{repo}/.runtime'
        assert row['env']['OPENCRAFT_LOCAL_RUNTIME_PROC_ROOT'] == '/proc'
        assert row['env']['OPENCRAFT_LOCAL_RUNTIME_PROTECTED_ROOTS'].split(',') == [
            str(repo / '.runtime'), str(repo / '.local/execution-separation'),
            *[str(repo / '.local/personal-relay' / name) for name in [
                '__pycache__', 'deployment', 'releases', 'reports', 'private', 'current', 'artifacts', 'backups',
                'compose/known_hosts', 'compose/mason-env-new.json', 'compose/site.env', 'compose/compose.sh',
                'compose/migration-receipt.json', 'compose/mason-smoke-expected.json', 'compose/sync-codex-auth.py',
                'compose/compose.mason.yaml', 'compose/migrate-mason-state.py']], '/extra-protection']
        protected = row['env']['OPENCRAFT_LOCAL_RUNTIME_PROTECTED_ROOTS'].split(',')
        # Owner checks both ancestor and descendant relations. A blanket owner
        # or compose root would suppress every future release candidate.
        release = str(repo / '.local/personal-relay/compose/releases/obsolete')
        assert not any(release == root or release.startswith(root + '/') or root.startswith(release + '/')
                       for root in protected)
        assert str(repo / '.local/personal-relay/compose/site.env') in protected
    monkeypatch.setenv('NPM_EXIT', '7')
    assert runner.main(['--apply']) == 7


def test_opencraft_owner_runner_reports_missing_checkout_and_timeout(tmp_path, monkeypatch, capsys):
    runner = load_upkeep('opencraft_local_runtime')
    monkeypatch.setattr(runner, 'REPO', tmp_path / 'absent')
    assert runner.main([]) == 1
    assert 'Cannot run' in capsys.readouterr().err

    commands = []

    def timeout(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 124)

    monkeypatch.setattr(runner.subprocess, 'run', timeout)
    assert runner.main(['--apply']) == 124
    assert '700 seconds' in capsys.readouterr().err
    assert commands == [['/usr/bin/timeout', '--signal=TERM', '--kill-after=5s', '700', 'npm', 'run',
                         'maintenance:local-runtime', '--', '--apply']]


def test_opencraft_launcher_references_snapshot_of_current_wrapper():
    import hashlib
    import shlex
    scripts = Path(__file__).resolve().parents[1] / '.claude/skills/devcloud-storage-upkeep/scripts'
    names = ('opencraft_local_runtime.py', 'opencraft_workspace_trim.mjs')
    manifest = {'files': [{'mode': '0444', 'name': name,
                           'sha256': hashlib.sha256((scripts / name).read_bytes()).hexdigest()}
                          for name in names]}
    digest = hashlib.sha256((json.dumps(manifest, indent=2) + '\n').encode()).hexdigest()[:16]
    launcher = (scripts / 'opencraft_local_runtime_run.sh').read_text().splitlines()
    root = f'/data/tools/devcloud-storage-upkeep/releases/{digest}'
    assert shlex.split(launcher[2]) == [
        '/usr/bin/python3', '-I', f'{root}/{names[0]}', '--apply',
    ]
    workspace = next(line for line in launcher if line.startswith('if /usr/bin/timeout '))
    assert shlex.split(workspace.removeprefix('if ').removesuffix('; then')) == [
        '/usr/bin/timeout', '--kill-after=5s', '180', '/root/.nvm/versions/node/v26.7.0/bin/node',
        f'{root}/{names[1]}', '--apply',
    ]


def test_opencraft_launcher_identifies_workspace_timeout(tmp_path):
    launcher = Path(__file__).resolve().parents[1] / (
        '.claude/skills/devcloud-storage-upkeep/scripts/opencraft_local_runtime_run.sh')
    script = launcher.read_text().replace('/usr/bin/python3', '/bin/true')
    timeout = tmp_path / 'timeout'
    timeout.write_text('#!/bin/sh\nexit 124\n')
    timeout.chmod(0o755)
    proc = subprocess.run(['bash', '-c', script.replace('/usr/bin/timeout', str(timeout))],
                          capture_output=True, text=True, timeout=5)
    assert proc.returncode == 124
    assert 'owner_prune_elapsed_seconds=' in proc.stdout
    assert 'workspace trim exceeded 180 seconds' in proc.stderr


def test_opencraft_workspace_trim_removes_only_idle_declared_artifacts(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node unavailable')
    root = tmp_path / '.local'
    stage = root / 'arbitrary-stage'
    for name in ('old', 'recent', 'live', 'unregistered', 'mounted', 'protected', 'node_modules', 'build', 'dist', 'handoff'):
        (stage / name).mkdir(parents=True)
    (stage / '.opencraft-disposable.json').write_text(json.dumps(
        dict(version=1, paths=['old', 'recent', 'live', 'mounted', 'protected', 'handoff'])))
    (stage / 'handoff/build-receipt.json').write_text('{}')
    subprocess.run(['git', 'init', '-q', str(stage)], check=True)
    (stage / '.gitignore').write_text('/dist/\n')
    (stage / 'package.json').write_text('{"scripts":{"build":"fixture"}}')
    (stage / 'pnpm-lock.yaml').write_text('lockfileVersion: 9')
    old = time.time() - 8 * 86400
    os.utime(stage, (old, old))
    module = Path(__file__).resolve().parents[1] / (
        '.claude/skills/devcloud-storage-upkeep/scripts/opencraft_workspace_trim.mjs')
    snippet = f"""
import {{ trim }} from {json.dumps(module.as_uri())};
import {{ basename }} from 'node:path';
const args = {{
    root: {json.dumps(str(root))}, report: () => {{}},
    mounted: async path => basename(path) === 'mounted',
    dockerReferences: async () => ({{ roots: [], unknown: false }}),
    inspect: async path => ({{
        ageDays: basename(path) === 'recent' ? 6.999 : 7,
        refs: basename(path) === 'live' ? [1] : [],
        gitDescendant: basename(path) === 'protected',
    }}),
}};
console.log(JSON.stringify([await trim(args), await trim({{...args, apply: true}})]));
"""
    preview, actual = json.loads(subprocess.check_output(
        [node, '--input-type=module', '-e', snippet], text=True, timeout=20))
    assert {Path(row['path']).name for row in preview if row['status'] == 'would-remove'} == {'old', 'dist', 'node_modules'}
    assert {Path(row['path']).name for row in actual if row['status'] == 'removed'} == {'old', 'dist', 'node_modules'}
    assert {path.name for path in stage.iterdir()} == {
        'recent', 'live', 'unregistered', 'mounted', 'protected', 'build', 'handoff', '.opencraft-disposable.json',
        'package.json', 'pnpm-lock.yaml', '.git', '.gitignore'}


def test_opencraft_workspace_trim_generated_paths_use_72_hour_idle_window(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node unavailable')
    root = tmp_path / '.local'
    now = 1_800_000_000
    for name, stage_hours in [('idle', 72), ('recent-stage', 71)]:
        stage = root / name
        (stage / 'node_modules').mkdir(parents=True)
        (stage / '.pnpm').mkdir()
        (stage / 'package.json').write_text('{}')
        (stage / 'pnpm-lock.yaml').write_text('lockfileVersion: 9')
        (stage / 'declared').mkdir()
        (stage / '.opencraft-disposable.json').write_text(json.dumps(
            dict(version=1, paths=['declared'])))
        mtime = now - stage_hours * 3600
        os.utime(stage, (mtime, mtime))
    module = Path(__file__).resolve().parents[1] / (
        '.claude/skills/devcloud-storage-upkeep/scripts/opencraft_workspace_trim.mjs')
    snippet = f"""
import {{ trim }} from {json.dumps(module.as_uri())};
import {{ basename }} from 'node:path';
const rows = await trim({{
    root: {json.dumps(str(root))}, now: {now * 1000}, report: () => {{}},
    mounted: async () => false,
    dockerReferences: async () => ({{ roots: [], unknown: false }}),
    inspect: async path => ({{
        ageDays: basename(path) === '.pnpm' ? 3 - 1 / 86400 : 3,
        refs: [],
    }}),
}});
console.log(JSON.stringify(rows));
"""
    preview = json.loads(subprocess.check_output(
        [node, '--input-type=module', '-e', snippet], text=True, timeout=20))
    rows = {str(Path(row['path']).relative_to(root)): row for row in preview}
    assert {path for path, row in rows.items() if row['status'] == 'would-remove'} == {'idle/node_modules'}
    assert rows['idle/.pnpm']['reason'] == 'idle less than 3 days'
    assert rows['idle/declared']['reason'] == 'idle less than 7 days'
    assert 'recent-stage/node_modules' not in rows


def test_opencraft_workspace_trim_reports_partial_scan_without_removing_unchecked(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node unavailable')
    root = tmp_path / '.local'
    stage = root / 'stage'
    for name in ('first', 'slow', 'remaining'):
        (stage / name).mkdir(parents=True)
    (stage / '.opencraft-disposable.json').write_text(json.dumps(
        dict(version=1, paths=['first', 'slow', 'remaining'])))
    module = Path(__file__).resolve().parents[1] / (
        '.claude/skills/devcloud-storage-upkeep/scripts/opencraft_workspace_trim.mjs')
    snippet = f"""
import {{ trim }} from {json.dumps(module.as_uri())};
await trim({{
    root: {json.dumps(str(root))}, apply: true, budgetMs: 500,
    mounted: async () => false,
    dockerReferences: async () => ({{ roots: [], unknown: false }}),
    inspect: async path => path.endsWith('/slow') ? new Promise(() => {{}}) : ({{ ageDays: 8, refs: [] }}),
}});
"""
    report = json.loads(subprocess.check_output([node, '--input-type=module', '-e', snippet], text=True, timeout=5))
    assert report['complete'] is False
    assert report['partial']['step'] == 'owner_tree_and_proc'
    assert report['partial']['path'] == str(stage / 'slow')
    assert report['partial']['known_candidates_remaining'] == 2
    assert [r['status'] for r in report['rows']] == ['removed']
    assert {p.name for p in stage.iterdir()} == {'slow', 'remaining', '.opencraft-disposable.json'}


def test_pnpm_failed_discovery_shard_does_not_block_other_store(multi_store_case, monkeypatch):
    p, root, _, logs = multi_store_case
    bad = root.parent / 'broken-store'
    bad.mkdir()
    config = root.parent / '.npmrc'
    config.write_text(f'store-dir={bad}\n')

    def inventory(failures):
        failures.append(([str(bad)], 'timed out'))
        return [config]

    monkeypatch.setattr(p, 'discovery_paths', inventory)
    assert p.main(['--execute', '--state-dir', str(logs)]) == 1
    rows = [json.loads(line) for line in next(logs.glob('pnpm*.jsonl')).read_text().splitlines()]
    assert str(bad) in rows[0]['reason']
    assert {row['store_root'] for row in rows[1:] if row['result'] == 'pruned'} == {str(root)}
    assert not (root / 'v11/cached').exists()


def test_docker_image_growth_is_observable_but_does_not_alert():
    g = load_upkeep('storage_growth_measure')
    root = 'docker:images'
    row = dict(root=root, status='ok', bytes=72 * g.GIB, owner='Docker images',
               alert_excluded=g.alert_exclusion(root))
    previous = dict(ts=0, rows=[dict(row, bytes=40 * g.GIB)])
    compared, top = g.compare([row], previous, 86400)
    assert top[0]['daily_bytes'] == 32 * g.GIB
    assert not g.is_alert(compared[0])


def test_pnpm_inventory_ignores_docker_mount_churn_and_isolates_other_changes(monkeypatch):
    p = load_upkeep('pnpm_store_prune')
    local = p.local
    snapshots = iter([
        {'/': 'ext4', '/data/docker/container-1': 'overlay'},
        {'/': 'ext4', '/data/docker/container-2': 'overlay', '/data/changed': 'tmpfs'},
    ])
    monkeypatch.setattr(local, 'mounts', lambda: next(snapshots))
    monkeypatch.setattr(local.os, 'scandir', lambda _: contextlib.nullcontext([]))
    monkeypatch.setattr(local.subprocess, 'run', lambda *a, **k: subprocess.CompletedProcess(
        a[0], 0, b'/data/store/v11\0/data/changed/v11\0', b''))
    failures = []
    assert local.inventory([], exclude={'/data/docker'}, failures=failures) == [Path('/data/store/v11')]
    assert failures == [(['/data/changed'], 'mount inventory changed during scan')]


def test_pnpm_discovery_uses_bounded_store_roots(monkeypatch):
    p = load_upkeep('pnpm_store_prune')
    root = '/data/system-tmp/.pnpm-store'
    monkeypatch.setattr(p.os.path, 'isdir', lambda path: str(path) == root)
    monkeypatch.setattr(p.Path, 'glob', lambda self, pattern: [])
    monkeypatch.setattr(p.Path, 'is_dir', lambda self: str(self) == root + '/v11')
    assert p.discovery_paths([]) == [p.Path(root + '/v11')]

def test_growth_discovers_clone_worktrees_and_sanitizes_remote(tmp_path, monkeypatch):
    g = load_upkeep('storage_growth_measure')
    monkeypatch.setattr(g, 'CODE_ROOT', str(tmp_path))
    monkeypatch.setattr(g, 'project_source_owner', lambda _: None)
    clone = tmp_path / 'new-clone'
    subprocess.run(['git', 'init', '-q', str(clone)], check=True)
    subprocess.run(['git', '-C', str(clone), 'remote', 'add', 'origin',
                    'https://user:secret@example.org/team/repo.git?private=value'], check=True)
    child = clone / '.worktrees'
    child.mkdir()
    assert g.owner(str(clone), []) == 'git clone example.org/team/repo'
    assert g.owner(str(child), []) == 'git clone example.org/team/repo 的 linked worktrees'
    assert str(child) in g.split_targets(str(tmp_path), [])
    assert g.owner(str(clone / 'unrelated'), []) == 'unknown'


def test_growth_attributes_external_linked_bucket_by_git_common_dir(tmp_path, monkeypatch):
    g = load_upkeep('storage_growth_measure')
    monkeypatch.setattr(g, 'CODE_ROOT', str(tmp_path))
    primary = tmp_path / 'bb-codex-home-package'
    subprocess.run(['git', 'init', '-q', str(primary)], check=True)
    (primary / 'README').write_text('fixture')
    subprocess.run(['git', '-C', str(primary), 'add', 'README'], check=True)
    subprocess.run(['git', '-C', str(primary), '-c', 'user.email=a@b', '-c', 'user.name=test',
                    'commit', '-qm', 'initial'], check=True)
    bucket = tmp_path / '.worktrees'
    bucket.mkdir()
    worktree = bucket / 'agy-142'
    subprocess.run(['git', '-C', str(primary), 'worktree', 'add', '-q', str(worktree)], check=True)
    monkeypatch.setattr(g, 'project_source_owner',
                        lambda path: 'BB project bb fork source' if path == str(primary) else None)
    assert g.owner(str(bucket), []) == 'BB project bb fork source 的 linked worktrees'
    assert g.owner(str(worktree), []) == 'BB project bb fork source 的 linked worktrees'


def test_bb_ci_cache_is_attributed_and_excluded_from_growth_alerts():
    g = load_upkeep('storage_growth_measure')
    root = '/root/.cache/bb-ci'
    assert g.owner(root, g.fingerprints()) == 'BB fork 本地 CI 缓存（owner 自限）'
    row = dict(root=root, status='ok', bytes=15 * g.GIB, owner=g.owner(root, g.fingerprints()),
               alert_excluded=g.alert_exclusion(root))
    history = [dict(ts=2 * 86400, rows=[dict(row, bytes=10 * g.GIB)]),
               dict(ts=86400, rows=[dict(row, bytes=4 * g.GIB)])]
    g.assess_growth([row], history)
    assert row['growth_status'] == 'excluded'
    compared, top = g.compare([row], history[0], 3 * 86400)
    assert top[0]['root'] == root and not g.is_alert(compared[0])
