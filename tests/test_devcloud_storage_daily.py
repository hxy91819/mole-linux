"""Daily storage checks use archived evidence or fixture probes, never host config."""
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import subprocess

import pytest


SOURCE = Path(__file__).resolve().parents[1] / '.claude/skills/devcloud-storage-upkeep/scripts/daily_storage_check.py'
spec = importlib.util.spec_from_file_location('storage_daily', SOURCE)
daily = importlib.util.module_from_spec(spec)
spec.loader.exec_module(daily)
NOW = datetime(2026, 12, 12, 7, 30, tzinfo=timezone(timedelta(hours=8)))


def run(hour, key, output=None, *, trigger='schedule', status='skipped'):
    at = (NOW.replace(hour=hour, minute=7).timestamp()) * 1000
    return dict(id=key, scheduledFor=at, startedAt=at, finishedAt=at + 10_000, trigger=trigger,
                status=status, output=output, exitCode=0)


def test_docker_lock_requires_consecutive_scheduled_slots_even_after_recovery():
    blocked = 'docker: skipped: Docker cleanup lock busy; cache limit not checked'
    rows = [run(7, 'recovered'), run(6, 'six', blocked),
            run(5, 'manual', blocked, trigger='manual'), run(4, 'four', blocked)]
    def check(values):
        c = daily.Check()
        daily.check_docker_runs(c, {}, daily.schedule(values, NOW), NOW)
        return c
    assert not check(rows).issues
    c = check(rows + [run(5, 'five', 'maintenance lock busy')])
    assert list(c.issues) == ['1:docker:consecutive-lock']
    assert c.issues['1:docker:consecutive-lock']['actual'][0] == [
        '2026-12-12T04:07:00+08:00', '2026-12-12T05:07:00+08:00']
    assert check(rows + [run(3, 'old', 'WARNING: eligible Docker images remain after cleanup: repo:tag',
                             status='succeeded')]).issues['1:docker:old-images']['actual'].endswith('repo:tag')


def test_scheduled_cursor_report_must_match_run():
    row = run(6, 'arun_expected', status='succeeded')
    ts = datetime.fromtimestamp(row['startedAt'] / 1000, daily.LOCAL).isoformat()
    report = dict(schema_version=1, mode='execute', complete=True, errors=[], run_id='arun_other', ts=ts)
    c = daily.Check()
    daily.check_cursor(c, {'cursor_state': report}, [row], NOW)
    assert list(c.issues) == ['1:cursor:report']
    report['run_id'] = row['id']
    c = daily.Check()
    daily.check_cursor(c, {'cursor_state': report}, [row], NOW)
    assert not c.issues


def test_growth_does_not_alert_on_new_baselines_and_preserves_missing_key_evidence():
    rows = [dict(root=root, bytes=0, status='ok') for root in (*daily.FEATURED, *daily.DOCKER_ROWS)
            if root != 'docker:images']
    samples = dict(schema_version=3, ts=NOW.timestamp(), rows=rows, fingerprint_coverage={'missing_exact': ['/missing']},
                   alerts=[dict(root='/new', baseline='new', owner='source', daily_bytes=99 * daily.GIB),
                           dict(root='/known', baseline='measured', owner='source', daily_bytes=21 * daily.GIB),
                           dict(root='/unknown', baseline='measured', owner='unknown', history_samples=3,
                                growth_total_bytes=3 * daily.GIB, growth_status='continuous_threshold_met')])
    c = daily.assess({'growth': samples}, NOW)
    assert set(c.issues) == {'6:fingerprint:/missing', '6:unmeasured:docker:images',
                             '6:growth:/known:daily', '6:growth:/unknown:continuous'}


@pytest.mark.parametrize('case', ['ok', 'incomplete', 'stale', 'missing', 'old-launcher'])
def test_daily_sweep_check_reads_the_latest_execute_report(tmp_path, monkeypatch, case):
    monkeypatch.setattr(daily, 'STATE', tmp_path)
    snap = tmp_path / 'releases' / ('a' * 16)
    snap.mkdir(parents=True)
    (snap / 'devcloud_sweep_run.sh').write_text('#!/bin/bash\n')
    for path in (snap / 'devcloud_sweep_run.sh', snap):
        path.chmod(0o555)
    monkeypatch.setattr(daily, 'RELEASES', snap.parent)
    started = NOW - timedelta(hours=30 if case == 'stale' else 1)
    stamp = started.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    if case != 'missing':
        (tmp_path / f'devcloud-sweep-{stamp}.json').write_text(json.dumps(dict(
            mode='execute', started=stamp, complete=case != 'incomplete',
            error='/proc scan failed at /proc/1' if case == 'incomplete' else None,
            summary={'removed delete: merged': {'items': 1, 'bytes': 10}}, archived=[])))
    (tmp_path / 'devcloud-sweep-29991231T000000Z.json').write_text(json.dumps(dict(mode='preview', started='x')))
    script = f'exec /bin/bash {snap}/devcloud_sweep_run.sh' + ('' if case == 'old-launcher' else ' --execute')
    task = {'show': {'execution': {'script': script}}, 'runs': []}
    c = daily.Check()
    daily.check_git(c, {'git': daily.sweep_probe(task, NOW)}, NOW)
    expected = {'ok': [], 'incomplete': ['8:git:incomplete'], 'stale': ['8:git:stale'],
                'missing': ['8:git:report'], 'old-launcher': ['1:git:deployment']}[case]
    assert sorted(c.issues) == expected
    for path in (snap, snap / 'devcloud_sweep_run.sh'):
        path.chmod(0o755)



def test_notice_uses_last_notification_not_last_observation_and_recovers():
    def issues(gib, extra=False):
        c = daily.Check()
        c.issue(5, '/data', '≥150 GiB', gib, 'df', -gib * daily.GIB)
        if extra:
            c.issue(6, 'new-root', '无告警', '/growing', 'metrics')
        return c.issues
    first, state = daily.select_notices(issues(145), {})
    assert set(first) == {'5:/data'}
    second, state = daily.select_notices(issues(135, extra=True), state)
    assert set(second) == {'6:new-root'}
    third, state = daily.select_notices(issues(125), state)
    assert set(third) == {'5:/data'}
    _, state = daily.select_notices({}, state)
    renewed, _ = daily.select_notices(issues(149), state)
    assert set(renewed) == {'5:/data'}


@pytest.mark.parametrize('is_bad', [False, True])
def test_live_silent_tick_and_push_once(monkeypatch, tmp_path, capsys, is_bad):
    messages = []
    def checked(*_):
        c = daily.Check()
        if is_bad:
            c.issue(5, '/data', '≥150 GiB', '149 GiB', 'df /data')
        return c
    def mock_notify(args, **kw):
        assert args == ['bb', 'thread', 'tell', daily.REPORT_THREAD, '--message-file', '-']
        messages.append(kw['input'])
        return subprocess.CompletedProcess(args, 0)
    monkeypatch.setattr(daily, 'collect', lambda _: {})
    monkeypatch.setattr(daily, 'assess', checked)
    monkeypatch.setattr(daily.subprocess, 'run', mock_notify)
    for trial in range(2):
        assert daily.main(['--state-dir', str(tmp_path)]) == 0
        out = capsys.readouterr()
        assert out.err == ''
        assert bool(out.out) == (is_bad and trial == 0)
    assert len(messages) == int(is_bad)
    if is_bad:
        assert '第 5 项 磁盘容量｜/data｜实测：可用 149 GiB｜原因：≥150 GiB' in messages[0]
    assert len(list(tmp_path.glob('20*.json'))) == 2


def test_replay_reads_archive_without_probes_or_state(monkeypatch, tmp_path, capsys):
    archive = tmp_path / 'replay.json'
    archive.write_text(json.dumps(dict(now=NOW.isoformat(), evidence={'disk:/data': 140 * daily.GIB})))
    monkeypatch.setattr(daily, 'collect', lambda *_: pytest.fail('replay probed the host'))
    path = tmp_path / 'not-created'
    assert daily.main(['--replay', str(archive), '--state-dir', str(path)]) == 0
    assert not path.exists()
    assert list(json.loads(capsys.readouterr().out)['issues']) == ['5:/data']






def test_notice_renders_docker_run_and_growth_as_short_chinese_lines():
    c = daily.Check()
    c.issue(1, 'docker:run-status', '定时执行应成功', [
        {'id': 'internal-id', 'status': 'failed', 'exitCode': 1,
         'scheduledFor': int(NOW.replace(hour=7, minute=7).timestamp() * 1000),
         'error': '容量 prune 失败'}], 'internal-command')
    c.issue(6, 'growth:/data/code/project:continuous', '连续增长达到阈值',
            {'root': '/data/code/project', 'growth_total_bytes': 4 * daily.GIB,
             'owner': 'unknown', 'unused_raw_field': 'excluded'}, 'internal-command')
    text = daily.render(NOW, c.issues)
    assert 'Docker 清理｜实测：1 轮异常：12-12 07:07 失败，退出码 1，容量 prune 失败' in text
    assert '/data/code/project｜实测：三样本累计增长 4.00 GiB，归属：未归属' in text
    assert 'internal-' not in text and 'unused_raw_field' not in text


@pytest.mark.parametrize('gib, stale, expected', [
    (14.8, '', set()),
    (30, '', set()),
    (31, '', {'6:bb-ci:/root/.cache/bb-ci:size'}),
    (14.8, '/root/.cache/bb-ci/workspaces/old', {'6:bb-ci:/root/.cache/bb-ci/workspaces:stale'}),
])
def test_bb_ci_cache_only_alerts_when_owner_limits_do_not_hold(gib, stale, expected):
    size = int(gib * daily.GIB)
    growth = dict(schema_version=3, ts=NOW.timestamp(), fingerprint_coverage={},
                  rows=[dict(root=daily.BB_CI, status='ok', bytes=size)],
                  alerts=[dict(root=daily.BB_CI, baseline='measured', owner='BB fork 本地 CI 缓存（owner 自限）',
                               alert_excluded='owner self-limited CI cache', history_samples=3,
                               growth_total_bytes=11 * daily.GIB, daily_bytes=25 * daily.GIB,
                               growth_status='excluded')])
    c = daily.Check()
    daily.check_growth(c, {'growth': growth}, NOW)
    daily.check_bb_ci(c, {'growth': growth, 'bb-ci': {'stale': stale}})
    assert {k for k in c.issues if 'bb-ci' in k} == expected
    if expected:
        line = daily.render(NOW, c.issues).splitlines()[1]
        assert line.startswith('- 第 6 项 增长计量｜/root/.cache/bb-ci')
        assert '{' not in line


def test_bb_ci_probe_reports_only_workspace_entries_older_than_48_hours(tmp_path):
    import os
    assert daily.bb_ci_probe(tmp_path / 'missing') == {'stale': ''}
    fresh, old = tmp_path / 'fresh', tmp_path / 'old'
    fresh.mkdir()
    (fresh / 'nested').mkdir()
    os.utime(fresh / 'nested', (0, 0))
    assert daily.bb_ci_probe(tmp_path) == {'stale': ''}
    old.mkdir()
    stamp = datetime.now().timestamp() - 49 * 3600
    os.utime(old, (stamp, stamp))
    assert daily.bb_ci_probe(tmp_path) == {'stale': str(old)}


def test_daily_sweep_check_lists_the_trees_that_wait_for_the_owner(tmp_path, monkeypatch):
    stamp = (NOW - timedelta(hours=1)).astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    decide = [{'path': f'/data/system-tmp/lonely-{i}', 'bytes': (9 - i) * daily.GIB,
               'reason': 'no main workspace found (same origin or shared root commit)'} for i in range(7)]
    monkeypatch.setattr(daily, 'STATE', tmp_path)
    monkeypatch.setattr(daily, 'immutable_script', lambda *_: tmp_path / 'devcloud_sweep_run.sh')
    task = {'show': {'execution': {'script': 'devcloud_sweep_run.sh --execute'}}}

    def check(decide, complete=True):
        report = tmp_path / f'devcloud-sweep-{stamp}.json'
        report.write_text(json.dumps({'mode': 'execute', 'started': stamp, 'complete': complete, 'summary': {},
                                      **({} if complete else {'error': '/proc unreadable'}),
                                      'archived': [], 'decide': decide, 'tmp': {'items': 9, 'lost': []}}))
        probe = daily.sweep_probe(task, NOW)
        c = daily.Check()
        daily.check_git(c, {'git': probe}, NOW)
        return c.issues
    issues = check(decide)
    [owner] = [k for k in issues if k.startswith('8:git:decide:')]
    assert not [k for k in issues if k.startswith('8:git:tmp:')]  # tmp is cleaned, not listed
    message = daily.render(NOW, issues)
    for i in range(5):  # the five largest, untruncated, with the report file
        assert f'/data/system-tmp/lonely-{i}' in message
    assert '/data/system-tmp/lonely-5' not in message and str(tmp_path / f'devcloud-sweep-{stamp}.json') in message
    assert '7 个' in issues[owner]['actual']
    # A changed list is a new notice, the same list grown by 20 GiB is not.
    assert owner not in check(decide[:-1] + [{**decide[-1], 'reason': 'Git cannot read this tree'}])
    assert set(check(decide)) == set(issues)
    grown = check([{**row, 'bytes': row['bytes'] + 20 * daily.GIB} for row in decide])
    _, prior = daily.select_notices(issues, {})
    assert daily.select_notices(grown, prior)[0] == {}
    # A round that stopped part way still lists what it planned, next to the stop itself.
    stopped = check(decide, complete=False)
    assert owner in stopped and '8:git:incomplete' in stopped


def test_what_the_owner_must_decide_is_one_notice_until_the_list_changes():
    def check(volumes, running):
        c = daily.Check()
        daily.check_owner(c, {'owner': {'volumes': volumes, 'running': running}})
        return c.issues

    volume = {'name': 'app-data', 'bytes': daily.GIB}
    first = check([volume], ['ollama.service'])
    assert len(first) == 2
    text = daily.render(NOW, first)
    assert 'app-data' in text and '1.00 GiB' in text and 'ollama.service' in text
    assert set(check([{**volume, 'bytes': 2 * daily.GIB}], ['ollama.service'])) == set(first)
    assert set(check([volume], ['ollama.service', 'new.service'])) != set(first)
    assert not check([], [])


def test_owner_probe_leaves_out_what_is_confirmed_young_or_shipped_with_the_system(tmp_path, monkeypatch):
    modes = tmp_path / 'modes.json'
    modes.write_text(json.dumps({'retained_volumes': [{'name': 'kept'}]}))
    monkeypatch.setattr(daily, 'MODES', modes)

    def command(args, timeout=30):
        if args[:3] == ['docker', 'volume', 'ls']:
            return 'kept\nsmall\nlarge\n'
        if args[:3] == ['docker', 'volume', 'inspect']:
            return '/v/' + args[-1]
        if args[0] == 'du':
            return ('9' if args[-1] == '/v/large' else '1') + '\t/v\n'
        if args[:2] == ['docker', 'ps']:
            return ('itfs\t2026-07-03 16:34:48 +0800 CST\nold\t2026-10-01 00:00:00 +0800 CST\n'
                    'test-run\t2026-12-11 00:00:00 +0800 CST\n')
        if 'list-units' in args:
            return 'mine.service loaded\nsshd.service loaded\nkb-vector-service.service loaded\n'
        return '/usr/lib/systemd/system/x' if args[2] == 'sshd.service' else '/etc/systemd/system/x'

    monkeypatch.setattr(daily, 'command', command)
    assert daily.owner_probe(NOW) == {'volumes': [{'name': 'large', 'bytes': 9}, {'name': 'small', 'bytes': 1}],
                                      'running': ['mine.service', 'old']}
