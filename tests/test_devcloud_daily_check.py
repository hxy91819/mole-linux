"""Regressions for cleanup reporting and daily checks; all mutations use fixtures."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / '.claude/skills/devcloud-storage-upkeep/scripts'


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('execute', [False, True])
def test_bb_storage_inventory_defers_unbound_destructive_operations(execute, monkeypatch):
    storage = load(SCRIPTS / 'bb_storage_maintenance.py')
    host = 'local'
    scan = dict(hostId=host, scannedAt=2, orphanCount=2, orphanBytes=10,
                leftoverWorktreeBytes=20, leftoverWorktrees=[{'path': '/local/worktree'}],
                externalWorktrees=[{'path': '/local/external'}],
                developerStorage={'path': '/local/dev', 'entries': [
                    dict(name='missing', current=False, sourcePathState='missing', sizeBytes=30),
                    dict(name='unknown', current=False, sourcePathState='unknown', sizeBytes=40),
                    dict(name='current', current=True, sourcePathState='missing', sizeBytes=50),
                ]})
    calls = []
    def call(*args):
        calls.append(args)
        if args[:2] == ('machine', 'list'):
            return [dict(id=host, type='persistent', status='connected', machineProviderId=None)]
        if args == ('storage', 'retention'):
            return {'policy': {'deleteDevDataOnCheckoutRemoval': False}}
        if args == ('storage', 'usage', '--machine', host):
            return {'report': {'scannedAt': 1}}
        if args == ('storage', 'usage', '--machine', host, '--rescan'):
            return {'report': scan, 'scan': {'state': 'idle'}}
        raise AssertionError(args)
    result = storage.maintain(call, execute)
    assert result['removed_bytes'] == 0
    assert result['external_worktree_count'] == 1
    assert result['actions']['remove-dev-instances']['paths'] == ['/local/dev/missing']
    assert result['actions']['remove-dev-instances']['unknown_entries'] == ['unknown']
    assert {row['result'] for row in result['actions'].values()} == {'deferred' if execute else 'preview'}


def test_bb_storage_rescan_refuses_enabled_developer_auto_cleanup():
    storage = load(SCRIPTS / 'bb_storage_maintenance.py')
    def call(*args):
        assert args == ('storage', 'retention')
        return {'policy': {'deleteDevDataOnCheckoutRemoval': True}}
    with pytest.raises(ValueError, match='may auto-remove'):
        storage.fresh_report(call, 'local')


def test_bb_storage_rescan_rejects_stale_report():
    storage = load(SCRIPTS / 'bb_storage_maintenance.py')
    def call(*args):
        if args == ('storage', 'retention'):
            return {'policy': {'deleteDevDataOnCheckoutRemoval': False}}
        return {'report': {'hostId': 'local', 'scannedAt': 1}, 'scan': {'state': 'idle'}}
    with pytest.raises(ValueError, match='no fresh'):
        storage.fresh_report(call, 'local')


@pytest.mark.parametrize('status', ['preview', 'ready', 'checkout', 'cwd', 'exe', 'argv',
                                    'relative-argv', 'bare-argv', 'environment', 'pid', 'port',
                                    'broker-port', 'late-start', 'unknown'])
def test_dev_instance_only_removes_one_proven_inactive_named_target(tmp_path, monkeypatch, status):
    storage = load(SCRIPTS / 'bb_storage_maintenance.py')
    monkeypatch.setenv('HOME', str(tmp_path))
    instance = tmp_path / '.bb-dev' / 'instance'
    instance.mkdir(parents=True)
    source = tmp_path / 'checkout'
    proc = tmp_path / 'proc'
    live = proc / '123'
    live.mkdir(parents=True)
    if status == 'checkout':
        source.mkdir()
    if status in ('cwd', 'exe'):
        (live / status).symlink_to(instance / 'entry')
    if status == 'argv':
        (live / 'cmdline').write_bytes(b'node\0--data-dir=' + os.fsencode(instance) + b'\0')
    if status == 'relative-argv':
        (live / 'cwd').symlink_to(tmp_path)
        (live / 'cmdline').write_bytes(b'node\0--data-dir=./.bb-dev/instance\0')
    if status in ('bare-argv', 'environment'):
        (live / 'cwd').symlink_to(instance.parent)
        args = b'node\0--data-dir\0instance\0' if status == 'bare-argv' else b'node\0'
        (live / 'cmdline').write_bytes(args)
    if status == 'environment':
        (live / 'environ').write_bytes(b'BB_DATA_DIR=instance\0')
    if status == 'pid':
        (instance / 'server.pid').write_text('123')
    if status == 'port':
        (instance / 'bb-app-runtime.json').write_text(json.dumps(
            {'pid': 456, 'serverUrl': 'http://localhost:12345'}))
    if status == 'broker-port':
        (instance / 'desktop-browser-broker.json').write_text(json.dumps(
            {'serverUrl': 'http://localhost:12345', 'url': 'ws://localhost:12346/desktop-browser'}))
    if status in ('port', 'broker-port'):
        monkeypatch.setattr(storage.subprocess, 'run', lambda *args, **kw:
                            subprocess.CompletedProcess([], 0, 'tcp LISTEN 0 5 127.0.0.1:12345 0.0.0.0:*\n'))
    guard = storage.instance_in_use
    def probe(path, source):
        result = guard(path, source, proc)
        if status == 'late-start' and result is None:
            (live / 'cmdline').write_bytes(b'node\0--data-dir=' + os.fsencode(instance) + b'\0')
        return result
    monkeypatch.setattr(storage, 'instance_in_use', probe)
    calls = []
    def call(*args):
        calls.append(args)
        assert args == ('storage', 'remove-dev-instances', '--machine', 'host', '--instance', 'instance', '--yes')
        instance.rmdir()
        return dict(removedCount=1, removedBytes=4096, stoppedProcessCount=0)
    entry = dict(name=instance.name, current=False, running=False, sourcePath=str(source),
                 sourcePathState='unknown' if status == 'unknown' else 'missing', sizeBytes=4096)
    action = dict(result='preview' if status == 'preview' else 'no measured candidates')
    storage.remove_developer_instances(call, 'host', dict(path=str(instance.parent), entries=[entry]),
                                       action, status != 'preview')
    assert len(calls) == (1 if status == 'ready' else 0)
    assert instance.exists() == (status != 'ready')
    assert action['removed_count'] == (1 if status == 'ready' else 0)
    assert action['removed_bytes'] == (4096 if status == 'ready' else 0)
    if status == 'ready':
        assert action['result'] == 'removed'
    elif status == 'preview':
        assert action['instances'][0]['result'] == 'ready'
    elif status != 'unknown':
        assert action['result'] == 'deferred'


def test_dev_instance_keeps_process_in_deleted_checkout_via_tmp_alias(tmp_path, monkeypatch):
    storage = load(SCRIPTS / 'bb_storage_maintenance.py')
    monkeypatch.setattr(Path, 'samefile', lambda self, other: True)
    process = tmp_path / 'proc' / '123'
    process.mkdir(parents=True)
    (process / 'cwd').symlink_to('/data/system-tmp/vanished/subdir (deleted)')
    assert '123 cwd' in storage.instance_in_use(tmp_path / 'instance', Path('/tmp/vanished'), process.parent)


@pytest.fixture
def bb_upgrade_home(tmp_path):
    mod = load(SCRIPTS / 'bb_upgrade_retention.py')
    base = tmp_path / '.local'
    opt = base / 'opt/bb'
    package = [opt / f'bb-fork-v0.52.0-202612{day}.1-linux-x64' for day in (15, 17, 18)]
    latest = base / 'state/bb-cutover/20261217.1'
    other = [
        base / 'state/bb-upgrades/20261018T021904Z',
        base / 'share/bb/maintenance/upgrades/20261207-0510',
        base / 'share/bb/maintenance/upgrade-20261215-1',
        opt / '.thread-search-release-test',
        opt / 'database-backup',
        opt / 'rollback/cli-before-20261215.4',
    ]
    rollback = opt / 'rollback/cli-backup-20261218.1'
    for p in [*other, *package, latest, rollback]:
        p.mkdir(parents=True)
        os.utime(p, (10, 10))
    os.utime(latest, (20, 20))
    (latest / 'backup').mkdir()
    (latest / 'backup/bb.db').touch()
    os.utime(latest, (20, 20))
    (rollback / 'machine').write_text(f"#!/bin/sh\nexec '{package[1]}/bin/bb' \"$@\"\n")
    result = opt / 'cutover-20261218.1.result.json'
    result.write_text(json.dumps(dict(status='succeeded', oldDir=str(package[1]), newDir=str(package[2]),
                                      cutoverId='20261218.1')))
    proc = tmp_path / 'proc'
    (proc / 'self').mkdir(parents=True)
    (proc / 'self/mountinfo').write_text('')
    return mod, tmp_path, proc, package, latest, rollback, other, result


def test_bb_upgrade_retention_keeps_latest_and_skips_exe_cwd_fd_and_mount(bb_upgrade_home):
    mod, home, proc, packages, latest, rollback, other, _ = bb_upgrade_home
    task = proc / '42'
    (task / 'fd').mkdir(parents=True)
    (task / 'exe').symlink_to(packages[0] / 'bin/node')
    (task / 'cwd').symlink_to(other[0])
    (task / 'fd/3').symlink_to(str(other[1] / 'bb.db') + ' (deleted)')
    (proc / 'self/mountinfo').write_text(f'1 2 3:4 / {other[2]}/nested rw - ext4 disk rw\n')
    active = lambda h, opt: (packages[2], {packages[2]})
    preview = mod.run(home, proc=proc, active=active, data=home / 'data')
    assert {Path(r['path']) for r in preview['items'] if r['result'] == 'ready'} == set(other[3:])
    assert all(p.exists() for p in other)
    actual = mod.run(home, proc=proc, active=active, execute=True, data=home / 'data')
    assert all(p.exists() for p in [*packages, latest, rollback, *other[:3]])
    assert all(not p.exists() for p in other[3:])
    assert actual['removed_bytes'] > 0
    assert {r['reason'] for r in actual['items'] if r['result'] == 'deferred'} == {
        'PID 42 exe', 'PID 42 cwd', 'PID 42 fd/3', 'Contains a mount'}


def test_bb_upgrade_retention_does_not_delete_with_unverified_rollback(bb_upgrade_home):
    mod, home, proc, packages, latest, rollback, other, _ = bb_upgrade_home
    (rollback / 'machine').write_text(f"exec '{packages[0]}/bin/bb'\n")
    with pytest.raises(ValueError, match='rollback CLI'):
        mod.run(home, proc=proc, active=lambda h, opt: (packages[2], {packages[2]}), execute=True, data=home / 'data')
    assert all(p.exists() for p in other)


def test_bb_upgrade_retention_reads_the_receipt_of_bbs_own_updater(bb_upgrade_home):
    mod, home, proc, packages, latest, rollback, other, result = bb_upgrade_home
    result.unlink()
    cutover = 'fork-v0-52-0-20261218-1-1797829869277'
    rollback.rename(rollback.with_name(f'cli-backup-{cutover}'))
    result.with_name(f'cutover-{cutover}.result.json').write_text(
        json.dumps({'status': 'succeeded', 'targetDir': str(packages[2])}))
    mod.run(home, proc=proc, active=lambda h, opt: (packages[2], {packages[2]}), execute=True, data=home / 'data')
    assert [p.exists() for p in packages] == [False, True, True]
    assert latest.exists() and not any(p.exists() for p in other)


def test_bb_backups_in_their_own_folders_leave_only_the_newest_with_a_database(bb_upgrade_home):
    mod, home, proc, packages, latest, *_ = bb_upgrade_home
    backups = home / 'data/bb-backups'
    old = [backups / 'cutover-20261015', home / '.bb-backups/20261029-fork', home / 'bb-upgrade-20261018']
    newest = [backups / f'bb-db-precutover-20261217{end}' for end in ('.db', '.db-wal', '.sha256')]
    log = backups / 'cutover-c582a9fc.log'  # newer than every backup, but it is no backup
    for path in old:
        path.mkdir(parents=True)
    for path in (*newest, log):
        path.touch()
    for age, paths in ((10, old), (30, newest), (40, [log])):
        for path in paths:
            os.utime(path, (age, age))
    (home / 'project').mkdir()
    mod.run(home, proc=proc, active=lambda h, opt: (packages[2], {packages[2]}), execute=True, data=home / 'data')
    assert all(p.exists() for p in newest) and (home / 'project').exists()
    assert not any(p.exists() for p in (*old, log, latest))
