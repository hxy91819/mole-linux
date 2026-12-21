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


def test_tmp_uses_first_summary_after_cutoff(tmp_path):
    log = tmp_path / 'clean.log'
    stderr = tmp_path / 'stderr'
    rows = [dict(event='summary', ts=NOW.replace(hour=h, minute=m, second=s).isoformat(),
                 path='/var/tmp', failed=0, status=status, scan='complete')
            for h, m, s, status in ((3, 29, 59, 'old'), (3, 30, 1, 'ok'), (5, 0, 0, 'failed'))]
    log.write_text('\n'.join(map(json.dumps, rows)))
    result = daily.tmp_probe(NOW, log, stderr)
    assert result['summaries'] == {'/var/tmp': rows[1]}
    c = daily.assess({'tmp': result}, NOW)
    assert set(c.issues) == {'3:/data/system-tmp'}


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


@pytest.mark.parametrize('fault', [None, 'later-incomplete', 'missing', 'mixed', 'late', 'none'])
def test_daily_git_requires_one_complete_invocation_including_brake(fault):
    start = NOW.replace(hour=6, minute=15)
    inv = 'b70928c15d4e4b288fe24452527b34b9'
    runs = [
        dict(id='brake-git', trigger='manual', status='succeeded', startedAt=start.timestamp() * 1000,
             output=f'Git tree execute launched; reports: example\ninvocation ID: {inv}\n'),
        dict(id='scheduled', trigger='schedule', status='succeeded',
             startedAt=(start + timedelta(minutes=15)).timestamp() * 1000,
             output='Git tree sweep already running; skipped.'),
    ]
    launches = daily.git_launches(runs if fault != 'none' else runs[1:], NOW)
    rows = []
    for stage, offset, duration in [('bb-environments', 1, 25), ('linked', 27, 578), ('clones', 606, 1664)]:
        prefix, schema, _ = daily.STAGES[stage]
        row_inv = 'another-invocation' if fault == 'mixed' and stage == 'clones' else inv
        path = f'/reports/{prefix}-20261212T221508Z.json'
        if fault == 'none' or (fault == 'missing' and stage == 'clones'):
            continue
        if fault == 'late' and stage == 'clones':
            duration = 2800
        report = dict(schema_version=schema, policy=stage, complete=True, error=None, mode='execute',
                      invocation_id=row_inv, bb_cli='/bin/bb', output=path, timings={'total_seconds': duration})
        rows.append(daily.stage_record(stage, row_inv, start.timestamp() * 1000,
                                       start + timedelta(seconds=offset), report, path + 'l'))
    c = daily.Check()
    daily.check_git(c, {'git': {'stages': rows, 'check': {}, 'launches': launches}}, NOW)
    if fault == 'later-incomplete':
        launches['later'] = {'start': NOW.replace(hour=7, minute=25).timestamp() * 1000, 'evidence': 'later'}
        c = daily.Check()
        daily.check_git(c, {'git': {'stages': rows, 'check': {}, 'launches': launches}}, NOW)
    if fault in (None, 'later-incomplete'):
        assert not c.issues
        assert c.notes['git:stages']['invocation'] == inv
    else:
        assert list(c.issues) == ['1:git:daily-coverage']
        message = daily.render(NOW, c.issues)
        assert message.count('- 第 1 项') == 1
        assert 'clone' in message and 'systemctl' not in message
        if fault != 'none':
            assert inv in message
        if fault == 'late':
            assert '/reports/git-tree-sweep-' in message


def test_git_alert_notification_uses_chinese_labels_deduplicated_and_bounded():
    c = daily.Check()
    alert = dict(stage='linked', kind='zero_deletions_for_3_days_with_growth',
                 path='/data/worktrees', bytes_by_day=[n * 2**30 for n in (7, 8, 11)],
                 retention_reasons=['BB environment: e1', 'BB environment: e2',
                                    'active within 24h', 'unpushed branch', 'locked'])
    c.issue(8, 'git-alert', 'expectation', alert, 'command')
    assert daily.render(NOW, c.issues).splitlines()[1] == (
        '- 第 8 项 Git 日检：关联工作树｜/data/worktrees｜三天大小：7.00 GiB → 8.00 GiB → 11.00 GiB'
        '｜主要保留原因：BB 环境或未归档线程、24 小时内活跃、分支未推送')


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
