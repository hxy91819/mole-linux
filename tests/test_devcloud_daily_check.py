"""Regressions for cleanup reporting and daily checks; all mutations use fixtures."""
from datetime import date, datetime, time, timedelta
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


daily = load(SCRIPTS / 'daily_git_cleanup_check.py')


sweep = load(SCRIPTS / 'git_tree_sweep.py')
GIB = 2**30
DAYS = [date(2026, 11, 21) + timedelta(days=i) for i in range(3)]


def kept(path, size, reason='locked', **fields):
    return dict(path=path, bytes=size, reason=reason, action='keep', **fields)


def test_retention_ranks_by_both_dimensions_without_counting_nested_bytes_twice():
    rows = [
        kept('/data/code/kept', 21 * GIB, 'locked: reason details'),
        kept('/data/code/kept/nested', 4 * GIB),
        kept('/data/code/a', 4, 'recent'),
        kept('/data/code/b', None, 'recent'),
        kept('/data/code/c', 3, 'recent'),
        dict(kept('/data/code/d', 50 * GIB), result='removed'),
        dict(kept('/data/code/e', 2 * GIB, 'final refusal: detail'), action='remove', result='kept'),
    ]
    ranking = sweep.summarize(rows)['retention']
    assert ranking['by_count'] == [
        {'reason': 'recent', 'count': 3}, {'reason': 'locked', 'count': 2}, {'reason': 'final refusal', 'count': 1}]
    assert [(row['reason'], row['bytes'], row['unmeasured']) for row in ranking['by_bytes']] == [
        ('locked', 21 * GIB, 0), ('final refusal', 2 * GIB, 0), ('recent', 7, 1)]
    assert ranking['by_bytes'][0]['largest_paths'] == [{'path': '/data/code/kept', 'bytes': 21 * GIB}]


def test_environment_retention_distinguishes_local_unknown_and_released_paths(tmp_path):
    local = tmp_path / 'used'
    local.mkdir()
    (local / 'data').write_bytes(b'data')
    rows = [
        kept(str(local), None, 'unarchived threads', host_id='local'),
        kept(str(local), None, 'different/unknown host', host_id='remote'),
        dict(kept(str(local), None, host_id='local'), action='release-protection'),
        kept(str(local), None, 'environment destroyed', host_id='local'),
    ]
    items = []
    ranked = sweep.environment_retention(rows, 'local', report_items=items)['by_bytes']
    assert [(row['reason'], row['unmeasured']) for row in ranked] == [
        ('unarchived threads', 0), ('different/unknown host', 1)]
    assert ranked[0]['bytes'] > 0
    assert ranked[1]['bytes'] is None
    assert daily.protection_members({'items': rows, 'retention_items': items}) == {}


@pytest.mark.parametrize('stage', list(daily.STAGES))
@pytest.mark.parametrize('size,alert', [(20 * GIB, False), (20 * GIB + 1, True)])
def test_large_retention_threshold_for_each_stage(stage, size, alert):
    rows = [kept('/data/code/large', size, reason='Git registration unavailable')]
    reports = {(stage, 'today'): dict(complete=True, items=rows, summary=sweep.summarize(rows))}
    result = daily.assess(DAYS, {DAYS[-1]: 'today'}, reports, [{}, {}, {}])
    assert bool(result['alerts']) is alert
    if alert:
        [item] = result['alerts']
        assert item['stage'] == stage
        assert item['reason'] == 'Git registration unavailable'
        assert item['largest_paths'] == [{'path': '/data/code/large', 'bytes': size}]


@pytest.mark.parametrize('stage', ['clones', 'linked'])
@pytest.mark.parametrize('case', ['growth', 'deleted', 'incomplete', 'missing-day', 'unknown-size', 'flat'])
def test_three_completed_zero_delete_days_only_alert_for_matching_growth(stage, case):
    invocations = {day: str(day) for day in DAYS}
    reports = {(stage, invocations[day]): dict(complete=True, items=[kept('/tmp/project/sub', 1)]) for day in DAYS}
    root = '/data/system-tmp'
    sizes = [{root: size, '/data/code': size + 1} for size in (30 * GIB, 31 * GIB, 33 * GIB)]
    middle = reports[(stage, invocations[DAYS[1]])]
    if case == 'deleted':
        middle['items'][0]['result'] = 'removed'
    elif case == 'incomplete':
        middle['complete'] = False
    elif case == 'missing-day':
        del invocations[DAYS[1]]
    elif case == 'unknown-size':
        sizes[1][root] = None
    elif case == 'flat':
        sizes[2][root] = sizes[1][root]
    result = daily.assess(DAYS, invocations, reports, sizes)
    if case == 'growth':
        [alert] = result['alerts']
        assert alert['stage'] == stage
        assert alert['path'] == root
        assert alert['bytes_by_day'] == [30 * GIB, 31 * GIB, 33 * GIB]
        assert alert['retention_reasons'] == ['locked']
    else:
        assert result['alerts'] == []


def test_zero_deletions_small_three_day_growth_is_not_an_alert():
    stage = 'clones'
    reports = {(stage, day): dict(complete=True, items=[kept('/tmp/project', 1)]) for day in DAYS}
    sizes = [{'/data/system-tmp': 1, '/data/code': 2},
             {'/data/system-tmp': 2, '/data/code': 3},
             {'/data/system-tmp': 2 * GIB, '/data/code': 3}]
    result = daily.assess(DAYS, {day: day for day in DAYS}, reports, sizes)
    assert result['alerts'] == []


def test_same_growth_in_protection_and_zero_delete_reports_is_reported_once():
    root = '/data/code/project'
    sizes = [GIB, 2 * GIB, 4 * GIB]
    reports = {}
    for i, (day, size) in enumerate(zip(DAYS, sizes)):
        rows = [kept(root, size, reason=f'process {100 + i} holds file')]
        reports[('clones', day)] = dict(complete=True, items=rows, summary=sweep.summarize(rows))
    [alert] = daily.assess(DAYS, {day: day for day in DAYS}, reports,
                           [{root: size} for size in sizes])['alerts']
    assert alert['kind'] == 'retention_protection_continuous_growth'
    assert alert['corroborating_zero_deletions']['path'] == root
    assert alert['corroborating_zero_deletions']['bytes_by_day'] == sizes


def test_only_scheduled_invocation_with_execute_report_counts(tmp_path):
    today = DAYS[-1]
    invocation = 'a' * 32
    scheduled_for = int(datetime.combine(today, time(6, 30), daily.LOCAL).timestamp() * 1000)
    run = dict(scheduledFor=scheduled_for, status='succeeded', output=f'invocation ID: {invocation}')
    runs = [dict(run, trigger='manual'), dict(run, trigger='schedule')]
    assert daily.scheduled_invocations(runs, DAYS) == {today: invocation}
    assert daily.scheduled_invocations([runs[1], runs[1]], DAYS) == {today: None}
    stamp = (datetime.combine(today, time(6, 30), daily.LOCAL)
             .astimezone(daily.timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
    path = tmp_path / f'linked-worktree-sweep-{stamp}.json'
    report = dict(policy='linked', invocation_id=invocation, complete=True)
    path.write_text(json.dumps(dict(report, mode='dry-run')))
    assert daily.collect_reports(tmp_path, DAYS) == {}
    actual = dict(report, mode='execute')
    path.write_text(json.dumps(actual))
    assert daily.collect_reports(tmp_path, DAYS) == {('linked', invocation): actual}


@pytest.mark.parametrize('version', ['0.49.0', '0.46.1'])
def test_clean_path_does_not_reuse_injected_bb_cli(tmp_path, monkeypatch, version):
    clean = tmp_path / 'bb'
    clean.write_text(f'#!/bin/sh\n[ -z "$BB_CLI" ] || exit 7\nprintf "%s\\n" {version}\n')
    clean.chmod(0o755)
    monkeypatch.setenv('BB_CLI', '/not-the-clean-path/bb')
    server = tmp_path / 'server'
    server.write_text('#!/bin/sh\necho 0.49.0\n')
    server.chmod(0o755)
    observed = daily.version_check([str(server)], str(tmp_path))
    assert observed['match'] is (version == '0.49.0')
    assert observed['cli'] == str(clean)
    assert observed['cli_version'] == version
    assert observed['server_version'] == '0.49.0'


@pytest.mark.parametrize('reasons', [
    ['dirty working tree (including untracked)'] * 3,
    ['unpushed refs and no personal or internal remote'] * 3,
    ['process 10', 'process 11', 'process 12'],
])
@pytest.mark.parametrize('scenario', ['growth', 'flat', 'small', 'missing', 'partial', 'unmeasured'])
def test_normal_protection_only_alerts_on_valid_three_day_growth(reasons, scenario):
    stage = 'bb-environments'
    sizes = [30 * GIB, 31 * GIB, 33 * GIB]
    if scenario == 'flat':
        sizes[1] = sizes[0]
    if scenario == 'small':
        sizes[-1] -= 1
    reports = {}
    for day, reason, size in zip(DAYS, reasons, sizes):
        rows = [kept('/data/big', None if day == DAYS[1] and scenario == 'unmeasured' else size,
                     reason=reason)]
        reports[(stage, day)] = dict(complete=(scenario != 'partial' or day != DAYS[1]),
                                     items=rows, summary=sweep.summarize(rows))
    if scenario == 'missing':
        del reports[(stage, DAYS[1])]
    result = daily.assess(DAYS, {day: day for day in DAYS}, reports, [{}, {}, {}])
    if scenario == 'growth':
        [alert] = result['alerts']
        assert alert['kind'] == 'retention_protection_continuous_growth'
        assert alert['growth_total_bytes'] == 3 * GIB
        assert alert['largest_paths'][0]['path'] == '/data/big'
    else:
        assert result['alerts'] == []


@pytest.mark.parametrize(('stage', 'reason'), [
    ('linked', 'active within 24h'),
    ('clones', 'active within 7d (168h)'),
    ('linked', 'active within 12h'),
    ('bb-environments', 'BB activity within 24h'),
    ('bb-environments', 'provider workspace active within 24h'),
    ('linked', 'dirty working tree (including untracked); archive requires 30 days idle'),
    ('clones', 'stash exists; dirty archive requires 30 days idle'),
])
def test_time_window_growth_stays_in_retention_rankings_without_alert(stage, reason):
    reports = {}
    for day, gib in zip(DAYS, [30, 32, 35]):
        rows = [kept('/data/recent', gib * GIB, reason=reason)]
        reports[(stage, day)] = dict(complete=True, items=rows, summary=sweep.summarize(rows))
    result = daily.assess(DAYS, {day: day for day in DAYS}, reports, [{}, {}, {}])
    assert result['alerts'] == []
    ranking = result['stages'][stage]['retention']
    assert ranking['by_bytes'][0]['reason'] == reason
    assert ranking['by_bytes'][0]['bytes'] == 35 * GIB
    assert ranking['by_count'][0]['reason'] == reason
    assert ranking['by_count'][0]['count'] == 1


@pytest.mark.parametrize('reason', ['Git registration unavailable', 'gitdir missing',
                                    'remote query incomplete', 'check unknown',
                                    'clone recheck exceeded 120s; retry next round',
                                    'unresolved project reference', 'name collision',
                                    'alternates reference unknown: /data/code/repo'])
def test_evidence_gap_is_an_absolute_threshold_category(reason):
    assert daily.retention_class(reason) == 'evidence-gap'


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


@pytest.mark.parametrize('grow', [False, True])
def test_protection_growth_uses_only_shared_members(grow):
    reports = {}
    for i, day in enumerate(DAYS):
        rows = [kept('/data/stable', (20 + i * 2 * grow) * GIB, reason='unpushed branch')]
        if i == 0:
            rows.append(kept('/data/removed', GIB, reason='unpushed branch'))
        for j in range(i):
            rows.append(kept(f'/data/added-{j}', 10 * GIB, reason='unpushed branch'))
        reports[('clones', day)] = dict(complete=True, items=rows, summary=sweep.summarize(rows))
    report = daily.assess(DAYS, {day: day for day in DAYS}, reports, [{}, {}, {}])
    changes = report['stages']['clones']['retention_membership_changes']
    assert changes[0]['added'] == ['/data/added-0']
    assert changes[0]['removed'] == ['/data/removed']
    if grow:
        alert, = report['alerts']
        assert alert['bytes_by_day'] == [20 * GIB, 22 * GIB, 24 * GIB]
        assert alert['largest_paths'] == [dict(path='/data/stable', bytes=24 * GIB, growth_bytes=4 * GIB, bytes_by_day=[20 * GIB, 22 * GIB, 24 * GIB])]
    else:
        assert report['alerts'] == []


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

@pytest.mark.parametrize('reason', [
    'BB project source: proj',
    '嵌套于 /data/code/mono2，由该项目自行保留',
    'BB environment: env_abc',
    'BB worktree belongs to unarchived thread: thr_abc',
    'unarchived threads',
    'process 42 cwd',
    'process 42 cwd (inode ancestry: /data/unknown/path)',
    'active within 24h',
    'active within 7d (168h)',
    'alternates reference: /data/unknown/path',
])
@pytest.mark.parametrize('delta', [3, 20, 21])
def test_in_use_paths_only_alert_on_daily_growth_over_20_gib(reason, delta):
    root = '/data/code/project'
    sizes = [30 * GIB, 32 * GIB, (32 + delta) * GIB]
    reports = {}
    for day, size in zip(DAYS, sizes):
        rows = [kept(root, size, reason=reason)]
        reports[('clones', day)] = dict(complete=True, items=rows, summary=sweep.summarize(rows))
    result = daily.assess(DAYS, {day: day for day in DAYS}, reports, [{root: s} for s in sizes])
    assert result['stages']['clones']['retention']['by_bytes'][0]['reason'] in reason
    assert [r['kind'] for r in result['alerts']] == (['in_use_daily_growth'] if delta > 20 else [])


def test_zero_delete_reports_mixed_reasons_even_if_actionable_reason_outside_top_five():
    root = '/data/code/project'
    rows = [kept(root + '/locked', 1, reason='locked')]
    for i in range(6):
        rows.extend(kept(f'{root}/env-{i}-{j}', 1, reason=f'BB environment: env_{i}') for j in range(2))
    reports = {('linked', day): dict(complete=True, items=rows) for day in DAYS}
    samples = [{root: gib * GIB} for gib in (30, 32, 34)]
    [alert] = daily.assess(DAYS, {day: day for day in DAYS}, reports, samples)['alerts']
    assert alert['kind'] == 'zero_deletions_for_3_days_with_growth'
    assert alert['retention_reasons'][0] == 'locked'
    for r in reports.values():
        r['items'] = rows[1:]
    assert daily.assess(DAYS, {day: day for day in DAYS}, reports, samples)['alerts'] == []


@pytest.mark.parametrize('extra', [None, 'unpushed branch and no personal or internal remote',
                                  'alternates reference unknown: /data/code/consumer'])
def test_zero_delete_distinguishes_live_dependencies_from_actionable_reasons(extra):
    root = '/data/code/project/.worktrees'
    reports = {}
    samples = []
    for day, size in zip(DAYS, (23, 26, 28)):
        rows = [kept(f'{root}/{name}', size * GIB // 10, reason) for name, reason in [
            ('nested', '嵌套于 /data/code/project，由该项目自行保留'),
            ('env', 'BB environment: env_abc'),
            ('recent', 'active within 7d (168h)'),
            ('objects', f'alternates reference: {root}/env'),
            ('process', 'process 42 cwd'),
        ]]
        if extra:
            rows.append(kept(f'{root}/other', GIB, extra))
        reports[('clones', day)] = dict(complete=True, items=rows, summary=sweep.summarize(rows))
        samples.append({root: size * GIB})
    result = daily.assess(DAYS, {day: day for day in DAYS}, reports, samples)
    assert [a['kind'] for a in result['alerts']] == (
        ['zero_deletions_for_3_days_with_growth'] if extra else [])
    if extra:
        assert result['alerts'][0]['retention_reasons'][0] == extra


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
    preview = mod.run(home, proc=proc, active=active)
    assert {Path(r['path']) for r in preview['items'] if r['result'] == 'ready'} == set(other[3:])
    assert all(p.exists() for p in other)
    actual = mod.run(home, proc=proc, active=active, execute=True)
    assert all(p.exists() for p in [*packages, latest, rollback, *other[:3]])
    assert all(not p.exists() for p in other[3:])
    assert actual['removed_bytes'] > 0
    assert {r['reason'] for r in actual['items'] if r['result'] == 'deferred'} == {
        'PID 42 exe', 'PID 42 cwd', 'PID 42 fd/3', 'Contains a mount'}


def test_bb_upgrade_retention_does_not_delete_with_unverified_rollback(bb_upgrade_home):
    mod, home, proc, packages, latest, rollback, other, _ = bb_upgrade_home
    (rollback / 'machine').write_text(f"exec '{packages[0]}/bin/bb'\n")
    with pytest.raises(ValueError, match='rollback CLI'):
        mod.run(home, proc=proc, active=lambda h, opt: (packages[2], {packages[2]}), execute=True)
    assert all(p.exists() for p in other)
