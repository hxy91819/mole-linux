#!/usr/bin/env python3
"""Read-only DevCloud checks; see docs/DEVCLOUD_DAILY_CHECK_PROMPT.md."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta, timezone
import fcntl
import gzip
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

LOCAL = timezone(timedelta(hours=8))
GIB = 2**30
PROJECT = 'proj_8d3wrcajxn'
# Inspection reports go to the DSH report-only thread (user 2026-12-21).
REPORT_THREAD = 'thr_fzszc4xf2h'
REPO = Path('/data/code/mole-linux')
RELEASES = Path('/data/tools/devcloud-storage-upkeep/releases')
STATE = Path.home() / '.local/state/devcloud-storage-upkeep'
METRICS = Path('/var/lib/devcloud-storage-upkeep')
TMP_LOG = Path('/data/metrics/devcloud-clean-tmp.log')
TMP_STDERR = TMP_LOG.with_name('devcloud-clean-tmp.stderr.log')
OLD = 'auto_3jiqtmzreq8'
CURSOR_UPDATE = 'auto_bgngb9bbyqk'
TASKS = {
    'docker': ('auto_1ih1erjpbqo', 70, 600, 1),
    'opencraft': ('auto_-vwoibpctju', 1500, 900, 1),
    'go': ('auto_vad6yvkpdeq', 70, None, 1),
    'git': ('auto_hukidoavox0', 1500, 120, 1),
    'pnpm': ('auto_yfr5p14dvnc', 8 * 1440, 900, 1),
    'brake': ('auto_idedelow-3g', 25, None, 1),
    'cursor': ('auto_uj15re2dgsw', 1500, 600, 1),
    'growth': ('auto_u4kos3to-di', 1500, 900, 1),
    'native': ('auto_ziaxnfa6kx4', 1500, None, 9),
}
STAGES = {'bb-environments': ('bb-environment-sweep', 1, 5),
          'linked': ('linked-worktree-sweep', 3, 20),
          'clones': ('git-tree-sweep', 2, 53)}
ROOTS = ('/data/system-tmp', '/var/tmp')
CACHE = ('/root/.cache/go-build', '/root/.cache/golangci-lint')
# BB fork local CI cache; its owner (ci-docker.mjs) prunes turbo/pnpm-store/24h workspaces.
BB_CI = '/root/.cache/bb-ci'
BB_CI_WORKSPACES = BB_CI + '/workspaces'
BB_CI_LIMIT = 30 * GIB
BB_CI_STALE_MINUTES = 48 * 60
DOCKER_ROWS = ('docker:images', 'docker:containers', 'docker:volumes', 'docker:build-cache')
FEATURED = (*CACHE, 'bb:threads', 'bb:non-thread', '/data/code/opencraft',
            '/data/opencraft-cd', '/data/bb-archives', '/data/code/opencraft-wt',
            '/data/code/mono2/.worktrees', '/data/root-migrated/agent-state/cursor/projects',
            '/data/root-migrated/agent-state/bb-deployment-checkpoints',
            '/data/root-storage-20260912/root/.local/share/cursor-agent/versions',
            '/data/root-storage-20260912/root/.local/share/pnpm/store')
NAMES = {1: '定时任务', 2: 'Go/Bazel 缓存', 3: '临时目录清理', 4: 'tmpfiles',
         5: '磁盘容量', 6: '增长计量', 8: 'Git 日检', 9: 'BB 原生存储'}


def read(path):
    return json.loads(Path(path).read_bytes())


def proc(args, timeout=30):
    return subprocess.run(args, capture_output=True, text=True, errors='replace', timeout=timeout)


def command(args, timeout=30):
    out = proc(args, timeout)
    if out.returncode:
        raise ValueError(f'{shlex.join(args)} exit={out.returncode}: {out.stderr.strip()[:400]}')
    return out.stdout.strip()


def attempt(fn):
    try:
        return fn()
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        return {'probe_error': str(exc)}


def bb_json(*args):
    return json.loads(command(['bb', *args]))


def schedule(runs, now):
    ms = int(now.timestamp() * 1000)
    return sorted((r for r in runs if r.get('trigger') == 'schedule' and
                   r.get('scheduledFor', ms + 1) <= ms and (r.get('startedAt') or r['scheduledFor']) <= ms),
                  key=lambda r: (r['startedAt'] or r['scheduledFor'], r['id']), reverse=True)


def task_probe(key, task_id, project=PROJECT):
    return {'show': attempt(lambda: bb_json('automation', 'show', task_id, '--project', project, '--json')),
            'runs': [] if key == 'retired' else bb_json('automation', 'runs', task_id, '--project',
                                                        project, '--limit', '200' if key in ('docker', 'brake', 'go', 'pnpm', 'git') else '30',
                                                        '--json')['runs']}


def task_cmd(key, row=None):
    task_id = CURSOR_UPDATE if key == 'cursor-update' else TASKS[key][0]
    project = 'proj_personal' if key == 'cursor-update' else PROJECT
    args = f'--output {row["id"]}' if row else '--limit 30'
    return f'bb automation runs {task_id} --project {project} {args} --json'


def immutable_script(task, filename):
    script = task['show']['execution']['script']
    pattern = rf'({re.escape(str(RELEASES))}/[0-9a-f]{{16}})/{re.escape(filename)}(?=\s|$)'
    paths = set(re.findall(pattern, script))
    if len(paths) != 1:
        raise ValueError(f'未找到唯一不可变快照: {filename}')
    directory = Path(paths.pop())
    if not (directory / filename).is_file() or directory.stat().st_mode & 0o222 or (directory / filename).stat().st_mode & 0o222:
        raise ValueError(f'快照不可读或可写: {directory / filename}')
    return directory


def json_lines(output):
    for line in (output or '').splitlines():
        if line.lstrip().startswith('{'):
            yield json.loads(line)


def line_file(path):
    opener = gzip.open if path.suffix == '.gz' else open
    with opener(path, 'rt') as file:
        for line in file:
            try:
                yield json.loads(line)
            except ValueError:
                # Writers may still be appending the last line. Missing proof
                # is handled by the corresponding summary/window check.
                continue


def disk_probe(path):
    return int(command(['df', '-B1', '--output=avail', path]).splitlines()[-1])


def cache_probe(path):
    path = Path(path)
    if not path.is_dir() or path.is_symlink():
        return {'physical': False}
    return {'physical': True, 'bytes': int(command(['du', '-sx', '-B1', str(path)], 240).split()[0]),
            'old': command(['find', str(path), '-mindepth', '2', '-maxdepth', '2', '-type', 'f',
                            '-name', '*-[ad]', '-mmin', '+1520', '-print', '-quit'], 120)}


def bb_ci_find(workspaces=BB_CI_WORKSPACES):
    return ['find', str(workspaces), '-mindepth', '1', '-maxdepth', '1',
            '-mmin', f'+{BB_CI_STALE_MINUTES}', '-print', '-quit']


def bb_ci_probe(workspaces=BB_CI_WORKSPACES):
    path = Path(workspaces)
    if not path.is_dir() or path.is_symlink():
        return {'stale': ''}
    return {'stale': command(bb_ci_find(path), 120)}


def slot(now, hour, minute):
    start = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return start if start <= now else start - timedelta(days=1)


def tmp_probe(now, log=TMP_LOG, stderr_log=TMP_STDERR):
    start = slot(now, 3, 30)
    summaries, failed = {}, []
    for row in line_file(log):
        if row.get('event') not in ('summary', 'failed'):
            continue
        at = datetime.fromisoformat(row['ts'])
        if not start < at <= now:
            continue
        if row['event'] == 'summary' and row['path'] in ROOTS:
            summaries.setdefault(row['path'], row)
        elif row['event'] == 'failed':
            failed.append(row)
    stderr = (command(['tail', '-20', str(stderr_log)])
              if stderr_log.exists() and start.timestamp() < stderr_log.stat().st_mtime <= now.timestamp() else None)
    return {'summaries': summaries, 'failed': failed, 'stderr': stderr}


def git_launches(runs, now):
    launches = {}
    for run in runs:
        start = run.get('startedAt') or run.get('scheduledFor')
        if (run.get('trigger') not in ('schedule', 'manual') or run.get('status') != 'succeeded'
                or not start or start > now.timestamp() * 1000):
            continue
        # BB records the brake dispatch as a manual run of this automation.
        # Require the execute launcher receipt, not merely a successful BB tick.
        output = run.get('output') or ''
        match = re.search(r'invocation ID: ([0-9a-f]{32})\b', output)
        if match and 'Git tree execute launched;' in output:
            launches[match[1]] = {'start': start, 'evidence': task_cmd('git', run)}
    return launches


def git_probe(task, now):
    snap = immutable_script(task, 'git_tree_sweep_run.sh')
    run = proc(['/usr/bin/python3', '-I', str(snap / 'daily_git_cleanup_check.py')], 120)
    check = json.loads(run.stdout)
    service = command(['systemctl', 'show', 'devcloud-git-tree-sweep.service', '-p', 'ActiveState', '-p', 'Result', '-p', 'InvocationID'])
    active_inv = re.search(r'(?m)^InvocationID=([0-9a-f]{32})$', service)
    launches = git_launches(task['runs'], now)
    current = now.replace(hour=0, minute=0, second=0, microsecond=0)
    stages = []
    for stage, (prefix, _, _) in STAGES.items():
        for path in sorted(STATE.glob(f'{prefix}-????????T??????Z.jsonl'), reverse=True):
            # Avoid opening unrelated historic or manual reports.
            at = datetime.strptime(path.stem[len(prefix) + 1:], '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)
            if not current - timedelta(days=1) <= at <= now:
                continue
            with path.open() as file:
                start = json.loads(file.readline())
            report_path = path.with_suffix('.json')
            report = read(report_path) if report_path.is_file() else None
            inv = (report or {}).get('invocation_id') or start.get('invocation_id')
            if inv not in launches:
                # Old start records lack an invocation. Never bind a completed
                # manual report by timestamp alone; pending uses systemd state.
                continue
            stages.append(stage_record(stage, inv, launches[inv]['start'], at, report, str(path)))
    worker = (snap / 'git_tree_sweep_worker.sh').read_text()
    launcher = (snap / 'git_tree_sweep_run.sh').read_text()
    configured = task['show']['execution']['script']
    contract = ('git_tree_sweep_run.sh --execute' in configured
                and 'git_sweep_hard_seconds=3180' in launcher
                and 'RuntimeMaxSec=$git_sweep_hard_seconds' in launcher
                and '--property=WorkingDirectory=/' in launcher
                and all(arg in worker for arg in ('bb_environment_sweep.py" --budget-minutes 5',
                                                    'worktree_sweep.py" --budget-minutes 15',
                                                    'git_sweep_clone_budget=30', 'git_tree_sweep_bb_cli.py')))
    locks = []
    for row in stages:
        for path in row.get('index_lock_paths', []):
            lock = attempt(lambda p=path: command(['git', '-C', p, 'rev-parse', '--path-format=absolute',
                                                    '--git-path', 'index.lock'], 5))
            locks.append({'path': path, 'index_lock': lock,
                          'exists': isinstance(lock, str) and Path(lock).is_file()})
    return {'check': check, 'exit': run.returncode, 'stages': stages, 'service': service, 'index_locks': locks,
            'launches': launches, 'active_invocation': active_inv[1] if active_inv else None,
            'contract': contract, 'snapshot': str(snap)}


def stage_record(stage, inv, scheduled, at, report, log):
    result = {'stage': stage, 'invocation': inv, 'scheduled': scheduled, 'start': at.timestamp(), 'log': log}
    if report is not None:
        fields = ('policy', 'schema_version', 'complete', 'error', 'mode', 'bb_cli', 'invocation_id',
                  'global_inventory', 'global_unresolved', 'unresolved', 'timings', 'output', 'summary',
                  'unresolved_mains', 'results', 'counts', 'prunes', 'failures', 'reviewed_comparison')
        result['report'] = {k: report[k] for k in fields if k in report}
        result['report']['discovery'] = {k: report.get('discovery', {}).get(k) for k in
                                         ('invalid_parent_markers', 'errors')}
        result['finished'] = at.timestamp() + report.get('timings', {}).get('total_seconds', 0)
        if stage == 'linked':
            result['index_lock_paths'] = [row['path'] for row in report.get('items', [])
                                          if row.get('path', '').startswith('/data/code/opencraft-wt/')
                                          and 'index.lock' in (row.get('reason') or '')]
        if stage == 'bb-environments':
            result['cleanup_details'] = [{k: row[k] for k in ('path', 'action', 'reason', 'result',
                                                             'status', 'thread_ids') if k in row}
                                         for row in report.get('items', [])]
        result['archives'] = [{k: row[k] for k in ('path', 'bytes', 'result', 'reason', 'archives',
                                                  'bundle_archive', 'deferred', 'execution_started_at') if k in row}
                              for row in report.get('items', []) if any(row.get(k) for k in
                                                                         ('archives', 'bundle_archive', 'deferred'))
                              or 'bundle_objects' in row or row.get('result') in ('removed', 'vanished')]
    return result


def pnpm_probe(task, now):
    runs = schedule(task['runs'], now)
    if not runs:
        return []
    run = runs[0]
    start = (run['startedAt'] or run['scheduledFor']) / 1000
    end = (run['finishedAt'] or now.timestamp() * 1000) / 1000
    logs = []
    for path in STATE.glob('pnpm-store-prune-????????T??????Z.jsonl'):
        at = datetime.strptime(path.stem.removeprefix('pnpm-store-prune-'), '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)
        if start - 1 <= at.timestamp() <= end:
            logs.append({'log': str(path), 'rows': list(line_file(path))})
    return logs


def opencraft_probe(task):
    snap = immutable_script(task, 'opencraft_local_runtime.py')
    local = REPO / '.claude/skills/devcloud-storage-upkeep/scripts'
    return {'file_matches': {name: (snap / name).read_bytes() == (local / name).read_bytes()
                             for name in ('opencraft_local_runtime.py', 'opencraft_workspace_trim.mjs')},
            'launcher_matches': (local / 'opencraft_local_runtime_run.sh').read_text() ==
            task['show']['execution']['script']}


def growth_probe(task):
    snap = immutable_script(task, 'storage_growth_measure.py')
    s = read(METRICS / 'metrics/latest.json')
    # Load the same owner resolver the measurement used; do not guess owners.
    source = snap / 'storage_growth_measure.py'
    sys.path.insert(0, str(snap))
    sys.dont_write_bytecode = True
    try:
        scope = {'__file__': str(source), '__name__': 'growth_check_source'}
        exec(compile(source.read_bytes(), str(source), 'exec'), scope)
        rules = scope['fingerprints']()
    finally:
        sys.path.pop(0)
    s['fingerprint_review'] = scope['fingerprint_coverage'](s['rows'], rules)
    return s


def collect(now):
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = {key: pool.submit(attempt, lambda k=key, i=t[0]: task_probe(k, i)) for key, t in TASKS.items()}
        jobs['retired'] = pool.submit(attempt, lambda: task_probe('retired', OLD))
        jobs['cursor-update'] = pool.submit(attempt, lambda: task_probe('cursor-update', CURSOR_UPDATE, 'proj_personal'))
        probes = {'pnpm_default': lambda: str((Path.home() / '.local/share/pnpm/store').resolve())
                  if (Path.home() / '.local/share/pnpm/store').is_dir() else '',
                  'gocache': lambda: command(['go', 'env', 'GOCACHE']), 'tmp': lambda: tmp_probe(now),
                  'tmpfiles': lambda: {'conf': Path('/etc/tmpfiles.d/tmp.conf').read_text(),
                                       'result': command(['systemctl', 'show', 'systemd-tmpfiles-clean.service',
                                                          '-p', 'Result', '--value'])},
                  'retention': lambda: bb_json('storage', 'retention')['policy'], 'bb-ci': bb_ci_probe,
                  'cursor_state': lambda: read(METRICS / 'cursor-sessions/latest.json'),
                  'cursor_update_state': lambda: read(Path.home() / '.local/state/agent-cli-updates/cursor.json')}
        probes.update({f'disk:{p}': lambda p=p: disk_probe(p) for p in ('/data', '/')})
        probes.update({f'cache:{p}': lambda p=p: cache_probe(p) for p in CACHE})
        values = {k: pool.submit(attempt, fn) for k, fn in probes.items()}
        tasks = {k: f.result() for k, f in jobs.items()}
        for key, fn in (('git', git_probe), ('pnpm', pnpm_probe),
                        ('opencraft', lambda t, _: opencraft_probe(t)),
                        ('growth', lambda t, _: growth_probe(t))):
            values[key] = pool.submit(attempt, lambda k=key, fn=fn: fn(tasks[k], now))
        return {'tasks': tasks, **{k: f.result() for k, f in values.items()}}


class Check:
    def __init__(self):
        self.issues = {}
        self.notes = {}
        self.unavailable = []

    def issue(self, item, key, expected, actual, evidence, severity=None):
        self.issues[f'{item}:{key}'] = dict(item=item, expected=expected, actual=actual,
                                           evidence=evidence, severity=severity)

    def value(self, source, key, item, evidence):
        if key not in source:
            self.unavailable.append(key)
            return None
        value = source[key]
        if isinstance(value, dict) and 'probe_error' in value:
            self.issue(item, key + ':unavailable', '可读取且能解析证据', value['probe_error'], evidence)
            return None
        return value

    def guarded(self, item, key, evidence, fn):
        result = attempt(fn)
        if isinstance(result, dict) and 'probe_error' in result:
            self.issue(item, key + ':invalid', '证据完整且可解析', result['probe_error'], evidence)


def info_size(n):
    return f'{n} B（{n / GIB:.2f} GiB）'


def check_tasks(c, data, now):
    tasks = data.get('tasks', {})
    for key, (task_id, freshness, timeout, item) in TASKS.items():
        evidence = task_cmd(key)
        task = c.value(tasks, key, item, evidence)
        if task is None:
            continue
        shown = c.value(task, 'show', item, f'bb automation show {task_id} --project {PROJECT} --json')
        if shown is not None:
            execution = shown.get('execution', {})
            if (shown.get('enabled') is not True or execution.get('mode') != 'script'
                    or timeout is not None and execution.get('timeoutMs') != timeout * 1000
                    or key == 'cursor' and (shown.get('trigger', {}).get('timezone') != 'Asia/Shanghai'
                                             or not re.search(r'/releases/[0-9a-f]{16}/cursor_session_sweep\.mjs\s', execution.get('script', ''))
                                             or '--execute' not in execution.get('script', '').split())):
                c.issue(item, key + ':config', f'{key} 已启用、script 模式及规定时限 {timeout or "见部署记录"}',
                        {k: v for k, v in shown.items() if k in ('enabled', 'execution', 'trigger')},
                        f'bb automation show {task_id} --project {PROJECT} --json')
        runs = schedule(task['runs'], now)
        if not runs:
            first_wait = (key in ('opencraft', 'cursor') and shown and shown.get('nextRunAt', 0) > now.timestamp() * 1000
                          and shown.get('createdAt', 0) > (now - timedelta(days=1)).timestamp() * 1000)
            if first_wait:
                c.notes[key] = '等待首次定时运行'
            else:
                c.issue(item, key + ':no-schedule', '有最近一次定时证据', '无 schedule 运行', evidence)
            continue
        latest = runs[0]
        age = (now.timestamp() - latest['scheduledFor'] / 1000) / 60
        c.notes[key + ':latest'] = {k: latest.get(k) for k in
                                    ('id', 'status', 'exitCode', 'scheduledFor', 'startedAt', 'finishedAt', 'skipReason')}
        if age > freshness:
            c.issue(item, key + ':stale', f'最近 schedule 距今 ≤{freshness} 分钟', f'{age:.1f} 分钟', evidence)
        allowed = ('succeeded', 'skipped', 'running')
        latest_allowed = ('succeeded',) if key in ('cursor', 'native') else allowed
        bad = [r for r in runs if key != 'native' and now.timestamp() * 1000 - r['scheduledFor'] <=
               (8 if key == 'pnpm' else 1) * 86400_000 and r['status'] not in allowed]
        if latest['status'] not in latest_allowed and latest not in bad:
            bad.insert(0, latest)
        if bad:
            if key == 'opencraft' and latest in bad:
                c.notes['opencraft:failed-schedules'] = bad
            else:
                c.issue(item, key + ':run-status', f'{key} 定时状态为 {"/".join(latest_allowed)}',
                    [dict({k: r.get(k) for k in ('id', 'status', 'exitCode', 'error', 'scheduledFor')},
                          error=next((line for line in (r.get('output') or '').splitlines()
                                      if re.search(r'rc=[1-9]|measure failed|timed out', line)), r.get('error'))
                          if key == 'docker' else r.get('error')) for r in bad],
                    task_cmd(key, bad[0]))
        if key == 'go':
            c.notes['go:bazel'] = [line for line in (latest.get('output') or '').splitlines()
                                   if line.startswith('Bazel output base: deleted')]
        checker = {'docker': check_docker_runs, 'opencraft': check_opencraft, 'cursor': check_cursor,
                   'pnpm': check_pnpm, 'growth': check_growth_run, 'native': check_native}.get(key)
        if checker:
            c.guarded(item, key, task_cmd(key, latest), lambda: checker(c, data, runs, now))
    retired = c.value(tasks, 'retired', 1, f'bb automation show {OLD} --project {PROJECT} --json')
    if retired:
        shown = c.value(retired, 'show', 1, f'bb automation show {OLD} --project {PROJECT} --json')
        if shown is not None:
            script = shown.get('execution', {}).get('script', '')
            lines = [s.strip() for s in script.splitlines() if s.strip() and not s.lstrip().startswith('#')]
            if shown.get('enabled') is not False or lines != ['exit 0']:
                c.issue(1, 'retired:config', '旧 tmp clone 停用且为空操作', f'enabled={shown.get("enabled")}; {lines}',
                        f'bb automation show {OLD} --project {PROJECT} --json')


def check_docker_runs(c, _, runs, now):
    runs = list(reversed([r for r in runs if now.timestamp() * 1000 - r['scheduledFor'] <= 86400_000]))
    locks, info = [], []
    for r in runs:
        output = r.get('output') or ''
        if any(s in output for s in ('Docker cleanup lock busy', 'maintenance lock busy')):
            locks.append(r)
        for line in output.splitlines():
            if any(t in line for t in ('build/push active', 'activity unknown', 'cache limit not checked', 'cache prune not confirmed')):
                info.append({'run': r['id'], 'detail': line})
            if 'eligible Docker images remain after cleanup' in line:
                c.issue(1, 'docker:old-images', '清理后无符合删除条件的旧镜像', line, task_cmd('docker', r))
    pairs = [(a, b) for a, b in zip(locks, locks[1:]) if b['scheduledFor'] - a['scheduledFor'] == 3600_000]
    if pairs:
        c.issue(1, 'docker:consecutive-lock', '不能连续两个整点定时轮因锁跳过',
                [[datetime.fromtimestamp(a['scheduledFor'] / 1000, LOCAL).isoformat(),
                  datetime.fromtimestamp(b['scheduledFor'] / 1000, LOCAL).isoformat()] for a, b in pairs],
                task_cmd('docker', pairs[-1][1]))
    c.notes['docker:skip_details'] = info


def check_opencraft(c, data, runs, _):
    latest = runs[0]
    out = latest.get('output') or ''
    owner = next((line for line in reversed(out.splitlines()) if re.search(r'\bsummary\b.*\bmode=apply', line)), None)
    trim = next((r for r in json_lines(out) if 'workspace_trim' in r), {})
    elapsed = re.search(r'(?m)^owner_prune_elapsed_seconds=(\d+)$', out)
    c.notes['opencraft:output'] = dict(owner_summary=owner, owner_elapsed=int(elapsed[1]) if elapsed else None,
                                      kept=[x for x in out.splitlines() if x.startswith('kept\t')], workspace=trim)
    if (latest.get('exitCode') != 0 or not owner or not elapsed or trim.get('workspace_trim') != 'apply'
            or trim.get('complete') is not True or not isinstance(trim.get('elapsed_ms'), int)
            or not isinstance(trim.get('timings'), dict)):
        cause = (f'exit-{latest["exitCode"]}' if latest.get('exitCode') != 0
                 else 'partial' if trim.get('complete') is False else 'missing-proof')
        c.issue(1, 'opencraft:execution:' + cause, 'exit=0，owner apply summary 和工作台完整输出（耗时、timings）',
                {'exit': latest.get('exitCode'), 'error': latest.get('error'), 'summary': owner,
                 'owner_elapsed': int(elapsed[1]) if elapsed else None,
                 'workspace': {k: trim.get(k) for k in ('complete', 'elapsed_ms', 'partial')},
                 'tail': out.splitlines()[-4:],
                 'failed_schedules': [{k: r.get(k) for k in ('id', 'exitCode', 'scheduledFor')}
                                      for r in c.notes.get('opencraft:failed-schedules', [])]}, task_cmd('opencraft', latest))
    static = c.value(data, 'opencraft', 1, f'bb automation show {TASKS["opencraft"][0]} --project {PROJECT} --json')
    shown = data['tasks']['opencraft'].get('show', {})
    if static is not None and (not static['launcher_matches'] or not all(static['file_matches'].values())
                               or shown.get('execution', {}).get('resolvedWorkingDirectory') != '/data/code/opencraft'):
        c.issue(1, 'opencraft:deployment', '工作目录、保存脚本和快照包装器/工作台均与仓库部署一致',
                {'cwd': shown.get('execution', {}).get('resolvedWorkingDirectory'), **static},
                f'bb automation show {TASKS["opencraft"][0]} --project {PROJECT} --json')


def check_pnpm(c, data, runs, _):
    latest = runs[0]
    logs = c.value(data, 'pnpm', 1, task_cmd('pnpm', latest))
    if logs is None:
        return
    if (latest.get('finishedAt') is None or
            latest['finishedAt'] - (latest.get('startedAt') or latest['scheduledFor']) > 900_000 or not logs):
        c.issue(1, 'pnpm:complete', '定时轮在 900 秒内结束并有 JSONL 证据', {'run': latest['id'], 'logs': logs},
                task_cmd('pnpm', latest))
    rows = [r for log in logs for r in log['rows']]
    errors = [r for r in rows if r.get('result') in ('discovery-error', 'error', 'failed')]
    if errors:
        c.issue(1, 'pnpm:errors', '发现和 prune 无错误', errors, ', '.join(log['log'] for log in logs))
    coverage = {r.get('store_root') for r in rows if r.get('store_root')}
    c.notes['pnpm:coverage'] = {'roots': sorted(coverage), 'rows': rows}
    expected = data.get('pnpm_default')
    if expected and expected not in coverage:
        c.issue(1, 'pnpm:home-store', 'JSONL 覆盖 HOME 默认 store 的物理根', expected,
                ', '.join(log['log'] for log in logs) or task_cmd('pnpm', latest))


def check_cursor(c, data, runs, _):
    run = runs[0]
    path = str(METRICS / 'cursor-sessions/latest.json')
    report = c.value(data, 'cursor_state', 1, path)
    if report is None:
        return
    c.notes['cursor:report'] = report
    ts = datetime.fromisoformat(report['ts']).timestamp() * 1000
    if not (report.get('schema_version') == 1 and report.get('mode') == 'execute'
            and report.get('complete') is True and report.get('errors') == [] and report.get('run_id') == run['id']
            and (run.get('startedAt') or run['scheduledFor']) <= ts <= (run.get('finishedAt') or 0)):
        c.issue(1, 'cursor:report', 'schema=1、execute、complete、无错误且报告属于最新 schedule', report, path)


def check_growth_run(c, _, runs, now):
    latest = runs[0]
    end = latest.get('finishedAt')
    if (latest['scheduledFor'] < slot(now, 7, 0).timestamp() * 1000 or not end
            or end > now.timestamp() * 1000 or latest.get('exitCode') != 0):
        c.issue(6, 'growth:scheduled-completion', '07:00 定时计量在日检前成功结束', c.notes['growth:latest'],
                task_cmd('growth', latest))


def check_native(c, _, runs, __):
    latest = runs[0]
    report = json.loads(latest.get('output') or '{}')
    c.notes['native:report'] = report
    if latest.get('exitCode') != 0 or report.get('error') or report.get('mode') != 'execute':
        c.issue(9, 'native:report', '定时原生清理成功并有 execute 报告', report, task_cmd('native', latest))
        return
    for name in ('remove-orphans', 'remove-dev-instances', 'retry-worktree-cleanup'):
        row = report.get('actions', {}).get(name, {})
        if row.get('result') == 'deferred' or any(i.get('result') == 'deferred' for i in row.get('instances', [])):
            c.issue(9, name + ':deferred', '候选无 deferred', row, task_cmd('native', latest))
        if any(type(row.get(k)) is not int for k in ('candidate_count', 'candidate_bytes')):
            c.issue(9, name + ':unmeasured', '候选数量和字节实测可用', row, task_cmd('native', latest))
    upgrades = report.get('upgrade_retention', {})
    if upgrades.get('mode') != 'execute':
        c.issue(9, 'upgrade-retention:report', '有 BB 升级备份保留报告',
                upgrades.get('error', '缺少 BB 升级备份执行报告'), task_cmd('native', latest))
    for row in upgrades.get('items', []):
        if row.get('result') == 'deferred':
            path = row['path']
            c.issue(9, 'upgrade-retention:' + path, '旧 BB 备份或程序包已收尾',
                    f"{path}：{row['reason']}", task_cmd('native', latest))


def check_fs(c, data):
    actual = c.value(data, 'gocache', 2, 'go env GOCACHE')
    if actual is not None and actual != CACHE[0]:
        c.issue(2, 'gocache:path', CACHE[0], actual, 'go env GOCACHE')
    for path in CACHE:
        du = f'du -sx -B1 {path}'
        value = c.value(data, f'cache:{path}', 2, du)
        if value is None:
            continue
        c.notes[f'cache:{path}'] = value
        if value.get('physical') is not True:
            c.issue(2, path + ':physical', '真实目录且非符号链接', value, f'test -d {path} && test ! -L {path}')
        else:
            size = value['bytes']
            if size > 100 * GIB:
                c.issue(2, path + ':size', '缓存 ≤100 GiB', info_size(size), du, size)
            if value['old']:
                c.issue(2, path + ':age', '无超过 1520 分钟的 depth-2 *-[ad] 普通文件', value['old'],
                        f"find {path} -mindepth 2 -maxdepth 2 -type f -name '*-[ad]' -mmin +1520 -print -quit")
    for path in ('/data', '/'):
        cmd = f'df -B1 --output=avail {path}'
        size = c.value(data, f'disk:{path}', 5, cmd)
        if size is not None:
            c.notes[f'disk:{path}'] = size
            if size < 150 * GIB:
                c.issue(5, path, f'{path} 可用 ≥150 GiB', info_size(size), cmd, -size)
    tmp = c.value(data, 'tmp', 3, str(TMP_LOG))
    if tmp is not None:
        c.notes['tmp'] = tmp
        for root in ROOTS:
            row = tmp['summaries'].get(root, {})
            if row.get('status') != 'ok' or row.get('failed') != 0 or row.get('scan') != 'complete':
                c.issue(3, root, '03:30 后首份 summary ok、failed=0、scan=complete',
                        {'path': root, 'summary': row, 'failures': tmp['failed']}, str(TMP_LOG))
        if tmp['stderr'] is not None:
            c.issue(3, 'stderr', 'stderr 在最近 03:30 后无更新', tmp['stderr'], f'tail -20 {TMP_STDERR}')
    conf = c.value(data, 'tmpfiles', 4, 'cat /etc/tmpfiles.d/tmp.conf; systemctl show systemd-tmpfiles-clean.service -p Result --value')
    if conf is not None:
        ages = [fields[5] for line in conf['conf'].splitlines() if (fields := line.split())
                and len(fields) >= 6 and not fields[0].startswith('#') and fields[1] == '/tmp']
        if ages != ['-'] or conf['result'] != 'success':
            c.issue(4, 'tmpfiles', '/tmp age=- 且 Result=success', {'ages': ages, 'result': conf['result']},
                    'cat /etc/tmpfiles.d/tmp.conf; systemctl show systemd-tmpfiles-clean.service -p Result --value')


def check_growth(c, data, now):
    retention = c.value(data, 'retention', 6, 'bb storage retention')
    if retention is not None:
        expected = dict(archiveAfterDays=30, deleteAfterDays=None, deleteStorageOnArchive=False)
        seen = {k: retention[k] for k in expected if k in retention}
        if seen != expected or seen.get('deleteStorageOnArchive') is not False:
            c.issue(6, 'retention', expected, seen, 'bb storage retention')
        c.notes['retention'] = retention
    tasks = data.get('tasks', {})
    updater = c.value(tasks, 'cursor-update', 6, task_cmd('cursor-update'))
    state = c.value(data, 'cursor_update_state', 6, '~/.local/state/agent-cli-updates/cursor.json')
    if updater is not None:
        runs = schedule(updater['runs'], now)
        run = runs[0] if runs else {}
        c.notes['cursor:update'] = {'run': run, 'state': state}
        if (run.get('status') not in ('succeeded', 'skipped') or
                run.get('scheduledFor', 0) < slot(now, 4, 22).timestamp() * 1000):
            c.issue(6, 'cursor:update-run', '最新 04:22 Cursor CLI 定时核验成功', run,
                    task_cmd('cursor-update', run or None))
    if state is not None and (state.get('status') in ('failed', 'error', 'invalid', 'rollback', 'rolled_back')
                              or state.get('error')
                              or any(x.get('result') in ('error', 'failed') for x in state.get('cursor_versions', []))):
        c.issue(6, 'cursor:update-state', 'Cursor CLI 版本校验和清理无错误', state,
                '~/.local/state/agent-cli-updates/cursor.json')
    cmd = f'cat {METRICS}/metrics/latest.json'
    sample = c.value(data, 'growth', 6, cmd)
    if sample is None:
        return
    if sample.get('schema_version') != 3 or not 0 <= now.timestamp() - sample['ts'] <= 25 * 3600:
        c.issue(6, 'growth:sample', 'schema=3 且采样不超过 25 小时', {'schema': sample.get('schema_version'),
                                                                  'ts': sample['ts']}, cmd)
        return
    rows = {r['root']: r for r in sample['rows']}
    comparisons = {r['root']: r for r in sample.get('comparisons', [])}
    c.notes['growth'] = {k: sample.get(k) for k in ('ts', 'interval_seconds', 'top5', 'timeouts', 'unknown_count',
                                                  'fingerprint_coverage', 'insufficient_history_count')}
    c.notes['growth'].update(
        timeout_details=[rows.get(r['root'], r) for r in sample.get('timeouts', [])],
        unknown_by_reason=dict(Counter(row.get('error', 'unknown') for row in rows.values()
                                       if row['status'] == 'unknown')),
        featured={root: {'row': rows.get(root), 'comparison': comparisons.get(root)} for root in FEATURED},
        partial=[r for r in rows.values() if r['status'] == 'partial'],
        vanished=[{'root': r['root'], 'vanished': r['vanished'], 'vanished_examples': r.get('vanished_examples', [])[:5]}
                  for r in rows.values() if r.get('vanished')],
        unknown_examples=[r for r in rows.values() if r['status'] == 'unknown'][:5])
    for coverage in (sample['fingerprint_coverage'], sample.get('fingerprint_review', {})):
        for root in coverage.get('missing_exact', []):
            c.issue(6, 'fingerprint:' + root, '已登记精确指纹有对应计量项', root, cmd)
    for row in sample.get('data_top_unknown', []):
        root = row['root'] if isinstance(row, dict) else row
        c.issue(6, 'data-top-unknown:' + root, '数据盘顶层有计量', row, cmd)
    for root in (*DOCKER_ROWS, *FEATURED):
        row = rows.get(root, {})
        if row.get('status') != 'ok' or type(row.get('bytes')) is not int:
            c.issue(6, 'unmeasured:' + root, '关键分项有实测字节', row or root, cmd)
    for alert in sample['alerts']:
        if alert.get('alert_excluded') or alert.get('baseline') != 'measured':
            continue
        root = alert['root']
        continuous = alert.get('growth_status') == 'continuous_threshold_met'
        if continuous and (alert.get('history_samples', 0) != 3 or alert.get('growth_total_bytes', 0) < 3 * GIB):
            continue
        if not continuous and (alert.get('owner') == 'unknown' or (alert.get('daily_bytes') or 0) <= 20 * GIB):
            continue
        severity = alert.get('growth_total_bytes') if continuous else alert.get('daily_bytes')
        c.issue(6, 'growth:' + root + (':continuous' if continuous else ':daily'),
                '三个有效样本严格递增且累计 ≥3 GiB 才报' if continuous else '已登记来源日增 ≤20 GiB',
                alert, cmd, severity)


def check_bb_ci(c, data):
    """The owner self-limits this cache; only alert when its limits are evidently not holding."""
    sample = data.get('growth')
    row = next((r for r in sample.get('rows', []) if r['root'] == BB_CI), {}) if isinstance(sample, dict) else {}
    if row.get('status') == 'ok' and type(row.get('bytes')) is int:
        c.notes['bb-ci:bytes'] = row['bytes']
        if row['bytes'] > BB_CI_LIMIT:
            c.issue(6, f'bb-ci:{BB_CI}:size', 'BB fork CI 缓存合计 ≤30 GiB（owner 自限 turbo 4 GiB、pnpm-store 20 GiB）',
                    info_size(row['bytes']), f'cat {METRICS}/metrics/latest.json', row['bytes'])
    find = shlex.join(bb_ci_find())
    probe = c.value(data, 'bb-ci', 6, find)
    if probe is not None and probe['stale']:
        c.issue(6, f'bb-ci:{BB_CI_WORKSPACES}:stale', 'workspaces 无超过 48 小时的条目（owner 每次运行删 24 小时以上）',
                probe['stale'], find)


def git_retention_label(reason):
    labels = (
        (r'^嵌套于 ', '由所属项目保留'), (r'^BB project source', 'BB 项目源'),
        (r'^BB environment|BB worktree|^unarchived threads', 'BB 环境或未归档线程'),
        (r'^(?:provider workspace )?active within 24h|^BB activity within 24h', '24 小时内活跃'),
        (r'active within', '近期活跃'), (r'^(?:process|live process)', '活进程引用'),
        (r'dirty snapshot would transform', 'Git 属性可能改写文件'),
        (r'dirty|stash', '有未提交改动'), (r'unpushed', '分支未推送'),
        (r'registration|gitdir|invalid git', 'Git 登记异常'), (r'^locked', '工作树已锁定'),
        (r'credential', '含凭据'), (r'collision', '名称碰撞'), (r'remote', '远端证据不足'),
        (r'timeout|exceeded|budget', '检查超时'), (r'reference', '仍有引用'),
    )
    return next((label for pattern, label in labels if re.search(pattern, reason, re.I)), '保留证据待核查')


def git_alert_text(alert):
    stage = {'clones': '独立克隆', 'linked': '关联工作树', 'bb-environments': 'BB 环境'}
    largest = (alert.get('largest_paths') or [{}])[0]
    path = alert.get('path') or largest.get('path') or '未定位'
    sizes = largest.get('bytes_by_day') or alert.get('bytes_by_day') or [None, None, largest.get('bytes', alert.get('bytes'))]
    trend = ' → '.join(f'{size / GIB:.2f} GiB' if size is not None else '无数据' for size in sizes)
    reasons = alert.get('retention_reasons') or [alert['reason']]
    labels = list(dict.fromkeys(git_retention_label(reason) for reason in reasons))[:3]
    return (f'{stage.get(alert["stage"], alert["stage"])}｜{path}｜三天大小：{trend}'
            f'｜主要保留原因：{"、".join(labels)}')


def check_git(c, data, now):
    path = 'daily_git_cleanup_check.py'
    probe = c.value(data, 'git', 8, path)
    if probe is None:
        return
    path = f'/usr/bin/python3 -I {probe.get("snapshot", "<git-snap>")}/daily_git_cleanup_check.py'
    check = probe['check']
    if probe.get('contract') is False:
        c.issue(1, 'git:deployment', '不可变 launcher --execute，cwd=/，53 分钟及三阶段预算',
                probe.get('snapshot'), f'bb automation show {TASKS["git"][0]} --project {PROJECT} --json')
    c.notes['git:check'] = {**check, 'stages': {stage: {k: v for k, v in row.items()
                                                        if k != 'affected_roots'}
                                              for stage, row in check.get('stages', {}).items()}}
    if check.get('error'):
        c.issue(8, 'git:check-error', 'Git 日检可读取报告', check['error'], path)
    if check.get('bb_version', {}).get('match') is not True and 'bb_version' in check:
        c.issue(8, 'git:bb-version', '干净 PATH 的 BB 版本与服务端 CLI 一致', check['bb_version'], path)
    for a in check.get('alerts', []):
        anchor = a.get('path') or a['reason']
        c.issue(8, f'{a["stage"]}:{a["kind"]}:{anchor}', '无超过阈值的 Git 保留或零删除增长告警',
                a, path, a.get('bytes') if a['kind'] == 'retention_over_20_gib' else
                a.get('growth_total_bytes') or (a['bytes_by_day'][-1] - a['bytes_by_day'][0]
                                                if a.get('bytes_by_day') else None))
    if probe.get('exit', 0) and not (check.get('alerts') or check.get('error') or check.get('bb_version', {}).get('match') is False):
        c.issue(8, 'git:check-exit', 'Git 日检成功或返回明确告警', probe['exit'], path)

    if 'stages' not in probe:
        c.unavailable.append('git:stage-details')
        return
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    cutoff = now.timestamp()
    launches = dict(probe.get('launches', {}))
    grouped = {}
    for row in probe['stages']:
        inv = row['invocation']
        launches.setdefault(inv, {'start': row['scheduled'], 'evidence': task_cmd('git')})
        grouped.setdefault(inv, {}).setdefault(row['stage'], []).append(row)

    def evaluate(inv, launch):
        rows, faults = {}, []
        start = launch['start'] / 1000
        finish = start
        cli = None
        for stage, (prefix, schema, limit) in STAGES.items():
            label = {'bb-environments': 'env', 'linked': 'linked', 'clones': 'clone'}[stage]
            entries = grouped.get(inv, {}).get(stage, [])
            row = entries[0] if len(entries) == 1 else {}
            report = row.get('report')
            log = report.get('output') if report else row.get('log')
            if not report:
                reason = '同阶段报告不唯一' if len(entries) > 1 else f'缺少 {prefix} JSON 完成报告'
            elif not (report.get('schema_version') == schema and report.get('policy') == stage
                      and report.get('complete') is True and report.get('error') is None
                      and report.get('mode') == 'execute' and report.get('invocation_id') == inv
                      and report.get('bb_cli') and not report.get('global_unresolved')
                      and not report.get('discovery', {}).get('errors')):
                reason = f'完成证据无效：complete={report.get("complete")}, error={report.get("error")}'
            elif (row['start'] + 1 < finish or row['finished'] > min(cutoff, start + limit * 60 + 1)
                  or type(report.get('timings', {}).get('total_seconds')) not in (int, float)):
                reason = '阶段顺序或结束时间超出该轮预算'
            elif cli is not None and report['bb_cli'] != cli:
                reason = '与此前阶段的 BB CLI 不一致'
            else:
                cli, finish = report['bb_cli'], row['finished']
                rows[stage] = row
                continue
            faults.append({'stage': label, 'reason': reason, 'report': log})
        return rows, faults

    candidates = sorted(((inv, launch) for inv, launch in launches.items()
                         if midnight.timestamp() <= launch['start'] / 1000 <= cutoff),
                        key=lambda pair: pair[1]['start'], reverse=True)
    evaluated = [(inv, launch, *evaluate(inv, launch)) for inv, launch in candidates]
    done = next((v for v in evaluated if not v[3]), None)
    pending = next((v for v in evaluated if v[0] == probe.get('active_invocation')
                    and re.search(r'(?m)^ActiveState=(active|activating)$', probe.get('service', ''))
                    and cutoff <= v[1]['start'] / 1000 + 53 * 60), None)
    chosen = done or pending or (max(evaluated, key=lambda v: len(v[2])) if evaluated else None)
    current = chosen[2] if chosen else {}
    earlier = sorted(((inv, launch) for inv, launch in launches.items()
                      if launch['start'] / 1000 < midnight.timestamp()),
                     key=lambda pair: pair[1]['start'], reverse=True)
    previous = {stage: rows[0] for stage, rows in grouped.get(earlier[0][0], {}).items()} if earlier else {}
    c.notes['git:stages'] = {'current': current, 'previous': previous, 'service': probe.get('service'),
                            'invocation': chosen[0] if chosen else None, 'index_locks': probe.get('index_locks')}
    if not done:
        if pending:
            c.notes['git:pending:invocation'] = pending[0]
        else:
            if chosen:
                inv, launch, _, faults = chosen
            else:
                inv, launch = '无', {'evidence': task_cmd('git')}
                faults = [{'stage': 'env / linked / clone', 'reason': '当天无带 invocation 的执行启动记录'}]
            c.issue(1, 'git:daily-coverage', '当天同一次执行在预算内完成 env、linked、clone',
                    {'invocation': inv, 'stages': faults},
                    launch['evidence'] + ''.join(f'；cat {shlex.quote(f["report"])}' for f in faults if f.get('report')))
    for stage, row in current.items():
        report = row['report']
        comparison = report.get('reviewed_comparison')
        if comparison and comparison.get('added'):
            c.issue(1, f'git:{stage}:reviewed-preview', '首批人工执行不增加预演之外候选',
                    comparison['added'], f'cat {row["log"]}')
        for a in row.get('archives', []):
            bundle = a.get('bundle_archive')
            if bundle and not (bundle.get('restore') and bundle.get('refs')
                               and (bundle.get('bundle') or (bundle.get('existing_copy') or {}).get('path'))):
                c.issue(8, f'{stage}:bundle-receipt:{a["path"]}', 'bundle 有已核验的副本及恢复回执',
                        bundle, f'cat {row["log"]}')
    if pending and not done:
        for stage, row in previous.items():
            if (row.get('report') or {}).get('complete') is not True or row['report'].get('error'):
                c.issue(1, f'git:{stage}:previous', '等待当日阶段时上一轮报告完整',
                        (row.get('report') or {}).get('error') or '上一轮不完整', row['log'])
    old = {a['path'] for a in previous.get('clones', {}).get('archives', []) if a.get('deferred')}
    new = {a['path'] for a in current.get('clones', {}).get('archives', []) if a.get('deferred')}
    c.notes['git:deferrals'] = {'repeated': sorted(old & new), 'added': sorted(new - old), 'cleared': sorted(old - new)}


def assess(data, now):
    c = Check()
    for item, name, fn in ((1, 'automation', lambda: check_tasks(c, data, now)),
                           (2, 'filesystem', lambda: check_fs(c, data)),
                           (6, 'metrics', lambda: check_growth(c, data, now)),
                           (6, 'bb-ci', lambda: check_bb_ci(c, data)),
                           (8, 'git', lambda: check_git(c, data, now))):
        c.guarded(item, name, name, fn)
    return c


def select_notices(issues, prior):
    previous = prior.get('active', {})
    notified, active = {}, {}
    for key, issue in issues.items():
        size = issue['severity']
        old = previous.get(key)
        if old is None or (size is not None and old.get('severity') is not None
                           and size - old['severity'] >= 20 * GIB):
            notified[key] = issue
            active[key] = {'severity': size}
        else:
            active[key] = old
    return notified, {'active': active}


TASK_LABELS = {'docker': 'Docker 清理', 'git': 'Git 清理', 'growth': '增长计量',
               'cursor': 'Cursor 会话清理', 'cursor-update': 'Cursor CLI 更新',
               'opencraft': 'OpenCraft 修剪', 'pnpm': 'pnpm 清理', 'go': 'Go/Bazel 清理',
               'brake': '水位刹车', 'native': 'BB 原生清理', 'retired': '旧 tmp clone 任务'}
FIELD_LABELS = {
    'path': '路径', 'root': '路径', 'stage': '阶段', 'report': '报告', 'invocation': '执行编号',
    'exit': '退出码', 'exitCode': '退出码', 'error': '原因', 'reason': '原因', 'status': '状态',
    'complete': '完整', 'scan': '扫描', 'failed': '失败数', 'bytes': '字节',
    'candidate_count': '候选数', 'candidate_bytes': '候选字节', 'removed_count': '删除数',
    'removed_bytes': '删除字节', 'cwd': '工作目录', 'owner_elapsed': 'owner 耗时（秒）',
    'elapsed_ms': '耗时（毫秒）', 'schema': '格式版本', 'ts': '采样时间',
    'enabled': '已启用', 'physical': '真实目录', 'expected': '期望', 'result': '结果',
    'ages': '清理年龄', 'cli_version': '命令行版本', 'server_version': '服务版本',
    'archiveAfterDays': '归档天数', 'deleteAfterDays': '自动删除天数',
    'deleteStorageOnArchive': '归档时删除存储',
}


def notice_value(value):
    if value is None:
        return '无'
    if isinstance(value, bool):
        return '是' if value else '否'
    if isinstance(value, list):
        return '、'.join(notice_value(entry) for entry in value[:3]) or '无'
    if isinstance(value, dict):
        return '，'.join(f'{label} {notice_value(value[key])}' for key, label in FIELD_LABELS.items()
                        if key in value) or '详见本机日检记录'
    return ' '.join(str(value).splitlines())[:350]


def notice_details(key, row):
    _, _, name = key.partition(':')
    family = name.split(':', 1)[0]
    target = TASK_LABELS.get(family, family)
    location = re.search(r'(?:^|:)(/[^:]+)', name)
    if location:
        target = location[1]
    actual = row['actual']
    if name.startswith('growth:/') or name.startswith('growth:docker:'):
        amount = actual['growth_total_bytes'] if name.endswith(':continuous') else actual['daily_bytes']
        window = '三样本累计增长' if name.endswith(':continuous') else '日增'
        owner = actual['owner'] if actual['owner'] != 'unknown' else '未归属'
        return actual['root'], f'{window} {amount / GIB:.2f} GiB，归属：{owner}'
    if name.endswith(':run-status') and isinstance(actual, list):
        runs = []
        for run in actual[:3]:
            at = run.get('scheduledFor')
            slot_text = datetime.fromtimestamp(at / 1000, LOCAL).strftime('%m-%d %H:%M') if at else '时间未知'
            status = {'failed': '失败', 'skipped': '跳过', 'running': '运行中'}.get(run.get('status'), '状态异常')
            runs.append(f'{slot_text} {status}，退出码 {notice_value(run.get("exitCode"))}'
                        + (f'，{notice_value(run["error"])}' if run.get('error') else ''))
        return target, f'{len(actual)} 轮异常：' + '；'.join(runs)
    if name == 'git:daily-coverage':
        stages = '；'.join(notice_value(stage) for stage in actual['stages'])
        return target, f'执行编号 {actual["invocation"]}，{stages}'
    if name.startswith('opencraft:execution:'):
        return target, notice_value(actual) + '；工作台：' + notice_value(actual.get('workspace'))
    if name in ('/data', '/') and row['item'] == 5:
        return name, '可用 ' + notice_value(actual)
    if isinstance(actual, dict) and isinstance(actual.get('summary'), dict):
        return target, notice_value(actual['summary']) if actual['summary'] else '缺少完成摘要'
    return target, notice_value(actual)


def render(now, issues):
    lines = [f'[每日存储检查 {now:%Y-%m-%d %H:%M:%S %z}] 不符合预期：']
    for key in sorted(issues, key=lambda k: (issues[k]['item'], k)):
        row = issues[key]
        item = row['item']
        if item == 8 and isinstance(row['actual'], dict) and 'kind' in row['actual']:
            lines.append(f'- 第 8 项 {NAMES[8]}：{git_alert_text(row["actual"])}')
            continue
        target, actual = notice_details(key, row)
        lines.append(f'- 第 {item} 项 {NAMES[item]}｜{target}｜实测：{actual}｜原因：{notice_value(row["expected"])}')
    return '\n'.join(lines)


def write(path, value):
    temp = path.with_suffix('.tmp')
    with temp.open('w') as output:
        json.dump(value, output, ensure_ascii=False, sort_keys=True)
        output.write('\n')
    temp.replace(path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--preview', action='store_true', help='Read live evidence and print JSON; never notify or touch state.')
    mode.add_argument('--replay', type=Path, help='Evaluate archived evidence and print JSON; never notify or touch state.')
    parser.add_argument('--state-dir', type=Path, default=STATE / 'daily-storage-check')
    args = parser.parse_args(argv)
    if args.replay:
        archive = read(args.replay)
        now = datetime.fromisoformat(archive['now'])
        data = archive['evidence']
    else:
        now = datetime.now(LOCAL)
        data = collect(now)
    c = assess(data, now)
    summary = dict(now=now.isoformat(), issues=c.issues, notes=c.notes, unavailable=c.unavailable)
    if args.preview or args.replay:
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
        return 0
    for key in sorted(set(c.unavailable)):
        c.issue(1, 'missing:' + key, '检查有证据', f'缺 {key}', key)
    os.umask(0o077)
    args.state_dir.mkdir(parents=True, exist_ok=True)
    with (args.state_dir / 'notice.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return publish(args.state_dir, now, c.issues, summary)


def publish(directory, now, issues, summary):
    state_path = directory / 'notified.json'
    prior = read(state_path) if state_path.exists() else {}
    notices, next_state = select_notices(issues, prior)
    summary['notices'] = list(notices)
    write(directory / f'{now:%Y%m%dT%H%M%S.%f%z}.json', summary)
    if notices:
        message = render(now, notices)
        try:
            subprocess.run(['bb', 'thread', 'tell', REPORT_THREAD, '--message-file', '-'],
                           input=message, capture_output=True, text=True, timeout=30, check=True)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f'日检通知未送达：{exc}', file=sys.stderr)
            return 1
        print(message)
    write(state_path, next_state)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
