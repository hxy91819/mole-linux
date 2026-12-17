#!/usr/bin/env python3
"""Read-only daily check of Git cleanup effectiveness and the BB CLI."""
import argparse
from collections import Counter
from datetime import datetime, time, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

LOCAL = timezone(timedelta(hours=8))  # Both schedules use Asia/Shanghai.
STATE = Path.home() / '.local/state/devcloud-storage-upkeep'
METRICS = Path('/var/lib/devcloud-storage-upkeep/metrics')
STAGES = {'bb-environments': 'bb-environment-sweep', 'linked': 'linked-worktree-sweep',
          'clones': 'git-tree-sweep'}
THRESHOLD = 20 * 2**30
GROWTH_THRESHOLD = 3 * 2**30
CLEAN_PATH = '/root/.local/bin:/usr/local/bin:/usr/bin:/bin'
PROJECT = 'proj_8d3wrcajxn'


def read_json(path):
    return json.loads(path.read_bytes())


def stamp_datetime(stamp):
    return datetime.strptime(stamp, '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc).astimezone(LOCAL)


def collect_reports(state, days):
    reports = {}
    for stage, prefix in STAGES.items():
        for path in state.glob(f'{prefix}-????????T??????Z.json'):
            if stamp_datetime(path.stem.removeprefix(prefix + '-')).date() not in days:
                continue
            report = read_json(path)
            invocation = report.get('invocation_id')
            if not invocation or report.get('policy') != stage or report.get('mode') != 'execute':
                continue
            key = (stage, invocation)
            # Ambiguous records cannot prove a completed zero-delete day.
            reports[key] = None if key in reports else report
    return reports


def scheduled_invocations(runs, days):
    ids = {}
    seen = set()
    for run in runs:
        if run['trigger'] != 'schedule':
            continue
        slot = datetime.fromtimestamp(run['scheduledFor'] / 1000, LOCAL)
        day = slot.date()
        if day not in days or slot.time() != time(6, 30):
            continue
        match = re.search(r'\binvocation ID: ([0-9a-f]{32})\b', run.get('output') or '')
        ids[day] = match[1] if day not in seen and run['status'] == 'succeeded' and match else None
        seen.add(day)
    return ids


def collect_sizes(directory, days):
    samples = {}
    for path in directory.glob('????????T??????Z.json'):
        stamp = stamp_datetime(path.stem)
        if stamp.date() not in days or not time(7) <= stamp.time() <= time(7, 30):
            continue
        sample = read_json(path)
        if datetime.fromtimestamp(sample['ts'], LOCAL).replace(microsecond=0) != stamp:
            raise ValueError(f'growth sample timestamp disagrees with {path}')
        day = stamp.date()
        samples[day] = None if day in samples else sample
    return [
        {row['root']: row['bytes'] if row['status'] == 'ok' else None for row in samples[day]['rows']
         if row['root'].startswith('/')} if samples.get(day) else {}
        for day in days
    ]


def affected_root_sizes(rows, samples):
    affected = {}
    current = samples[-1]
    for row in rows:
        path = Path(row['path'])
        if path.is_relative_to('/tmp'):
            path = Path('/data/system-tmp') / path.relative_to('/tmp')
        root = next((str(parent) for parent in (path, *path.parents) if str(parent) in current), None)
        if root:
            affected.setdefault(root, Counter())[row.get('reason', 'unknown')] += 1
    return [{'path': root, 'bytes_by_day': [sample.get(root) for sample in samples],
             'in_use_only': all(in_use_reason(reason) for reason in affected[root]),
             'retention_reasons': [reason for reason, _ in sorted(
                 affected[root].items(), key=lambda pair: (in_use_reason(pair[0]), -pair[1], pair[0]))[:5]]}
            for root in sorted(affected)]


# Absolute alerts need positive evidence of a broken or uncertain check.
# New protection reasons default to trend checks, not daily size alerts.
EVIDENCE_GAP = re.compile(
    r'unknown|unresolved|unavailable|incomplete|indeterminate|'
    r'gitdir missing|invalid git|registration disappeared|'
    r'remote (?:query|network|authentication|timeout|repository missing)|'
    r'local remote (?:missing|could not be checked)|'
    r'name collision|name reference|exceeded .*s|timed out|timeout|budget exhausted|'
    r'archive (?:push failed|sha verification failed)', re.I,
)
ACTIVE_WINDOW = re.compile(
    r'(?:(?:provider workspace )?active|BB activity) within \d+(?:\.\d+)?[hdw]'
    r'(?: \(\d+h\))?'
)
ARCHIVE_WINDOW = re.compile(
    r'(?:dirty working tree \(including untracked\); archive|stash exists; dirty archive)'
    r' requires \d+ days idle'
)


def project_source_reason(reason):
    return reason.startswith('BB project source') or (
        reason.startswith('嵌套于 ') and '由该项目自行保留' in reason)


def in_use_reason(reason):
    # Match the emitted reason, not words inside its path/ID. An observed
    # alternates consumer uses these objects; an unknown reference is a gap.
    return (project_source_reason(reason) or bool(ACTIVE_WINDOW.fullmatch(reason))
            or reason in ('BB environment', 'unarchived threads',
                          'BB worktree belongs to unarchived thread', 'alternates reference',
                          'live process cwd in provider workspace')
            or reason.startswith(('BB environment: ', 'BB worktree belongs to unarchived thread: ',
                                  'alternates reference: /'))
            or bool(re.fullmatch(r'process \d+ cwd(?: \(inode ancestry: .*\))?', reason)))


def in_use_daily_growth(stage, history, usable):
    if not all(usable[-2:]):
        return []
    by_day = []
    for report, ok in zip(history, usable):
        rows = report.get('retention_items', report.get('items', [])) if ok else []
        by_day.append({row['path']: row for row in rows
                       if row.get('result', row.get('action')) in ('keep', 'kept')
                       and in_use_reason(row.get('reason', '')) and type(row.get('bytes')) is int})
    alerts = []
    for path in sorted(by_day[-1].keys() & by_day[-2].keys()):
        latest = by_day[-1][path]
        sizes = [day.get(path, {}).get('bytes') for day in by_day]
        if sizes[-1] - sizes[-2] > THRESHOLD:
            alerts.append(dict(stage=stage, kind='in_use_daily_growth', path=path,
                               reason=latest['reason'], bytes_by_day=sizes,
                               growth_total_bytes=sizes[-1] - sizes[-2]))
    return alerts


def retention_class(reason):
    if reason.startswith(('unpushed refs', 'unpushed branch')):
        return 'protection'
    if in_use_reason(reason):
        return 'in-use'
    if ARCHIVE_WINDOW.fullmatch(reason):
        return 'time-window'
    return 'evidence-gap' if EVIDENCE_GAP.search(reason) else 'protection'


def stable_reason(reason):
    # PIDs are evidence, not bucket identities across dates.
    return re.sub(r'^process \d+(?= |$)', 'live process', reason)


def sustained_growth(sizes):
    return (len(sizes) == 3 and all(type(size) is int for size in sizes)
            and sizes[0] < sizes[1] < sizes[2]
            and sizes[2] - sizes[0] >= GROWTH_THRESHOLD)


def protection_members(report):
    groups = {}
    rows = report.get('retention_items', report.get('items', []))
    for row in rows:
        if row.get('result', row.get('action')) not in ('keep', 'kept') or not row.get('path'):
            continue
        reason = row.get('reason', 'unknown')
        if retention_class(reason) != 'protection':
            continue
        reason = reason.split(':', 1)[0].strip()
        members = groups.setdefault(stable_reason(reason), {})
        path = os.path.normpath(row['path'])
        size = row.get('bytes')
        members[path] = (max(size, members.get(path, 0))
                         if type(size) is int and members.get(path, 0) is not None else None)
    return groups


def retention_alerts(stage, ranking, history, usable, changes):
    if not ranking:
        return []
    alerts = [dict(stage=stage, kind='retention_over_20_gib', **bucket)
              for bucket in ranking['by_bytes'] if retention_class(bucket['reason']) == 'evidence-gap'
              and bucket['bytes'] is not None and bucket['bytes'] > THRESHOLD]
    samples = [protection_members(report) if ok else {} for report, ok in zip(history, usable)]
    for i in range(1, len(samples)):
        if not (usable[i - 1] and usable[i]):
            continue
        for reason in sorted(samples[i - 1].keys() | samples[i].keys()):
            before = samples[i - 1].get(reason, {}).keys()
            after = samples[i].get(reason, {}).keys()
            if before != after:
                changes.append(dict(reason=reason, sample_index=i, added=sorted(after - before),
                                    removed=sorted(before - after)))
    if not all(usable):
        return alerts
    for reason in sorted(samples[-1]):
        groups = [sample.get(reason, {}) for sample in samples]
        common = groups[0].keys() & groups[1].keys() & groups[2].keys()
        if not common or any(group[path] is None for group in groups for path in common):
            continue
        # One fixed set of outer paths across all days avoids counting nested
        # worktrees twice and keeps a newly added parent from masking growth.
        paths = [path for path in common if not any(str(parent) in common for parent in Path(path).parents)]
        sizes = [sum(group[path] for path in paths) for group in groups]
        if sustained_growth(sizes):
            growth = [dict(path=path, bytes=groups[-1][path], growth_bytes=groups[-1][path] - groups[0][path],
                           bytes_by_day=[group[path] for group in groups])
                      for path in paths if groups[-1][path] > groups[0][path]]
            growth.sort(key=lambda row: (-row['growth_bytes'], row['path']))
            alerts.append(dict(stage=stage, kind='retention_protection_continuous_growth',
                               reason=reason, bytes=sizes[-1], count=len(paths), unmeasured=0,
                               largest_paths=growth[:5], bytes_by_day=sizes,
                               growth_total_bytes=sizes[-1] - sizes[0]))
    return alerts


def assess(days, invocations, reports, samples):
    alerts, stages = [], {}
    for stage in STAGES:
        history = [reports.get((stage, invocations.get(day))) for day in days]
        usable = [r is not None and r.get('complete') is True and r.get('error') is None for r in history]
        latest = history[-1]
        ranking = latest.get('summary', {}).get('retention') if latest else None
        stages[stage] = status = {'report': latest.get('output') if latest else None,
                                  'complete': usable[-1], 'retention': ranking}
        status["retention_membership_changes"] = changes = []
        trends = retention_alerts(stage, ranking, history, usable, changes)
        alerts.extend(trends)
        alerts.extend(in_use_daily_growth(stage, history, usable))
        for change in changes:
            change["day"] = days[change.pop("sample_index")].isoformat()
        if stage == 'bb-environments':
            continue
        removed = [sum(row.get('result') == 'removed' for row in report['items']) if ok else None
                   for report, ok in zip(history, usable)]
        status['removed_by_day'] = removed
        status['growth_sample_days'] = sum(bool(sample) for sample in samples)
        if removed == [0, 0, 0]:
            kept = [row for row in latest['items'] if row.get('result', row['action']) in ('keep', 'kept')]
            status['affected_roots'] = affected_root_sizes(kept, samples)
            for growth in status['affected_roots']:
                sizes = growth['bytes_by_day']
                if growth['in_use_only'] or not sustained_growth(sizes):
                    continue
                # Report a single alert when the same tree dominates a protection
                # trend and its measured growth also explains the zero-delete alert.
                matching = next((trend for trend in trends
                                 if trend['kind'] == 'retention_protection_continuous_growth'
                                 and trend['largest_paths'][0]['path'] == growth['path']
                                 and trend['largest_paths'][0]['bytes'] == sizes[2]
                                 and trend['largest_paths'][0]['growth_bytes'] == sizes[2] - sizes[0]), None)
                if matching is not None:
                    matching['corroborating_zero_deletions'] = growth
                    continue
                alerts.append(dict(stage=stage, kind='zero_deletions_for_3_days_with_growth',
                                   reason='no removals in three complete scheduled executions', **growth))
    return {'days': [day.isoformat() for day in days], 'alerts': alerts, 'stages': stages}


def run(command, *, env=None):
    out = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30, check=True)
    return out.stdout.strip()


def version_check(server_command, clean_path=CLEAN_PATH):
    server_version = run([*server_command, '--version'])
    clean_env = {'HOME': str(Path.home()), 'PATH': clean_path, 'LANG': 'C'}
    path = shutil.which('bb', path=clean_path)
    try:
        clean_version = run(['bb', '--version'], env=clean_env)
        error = None
    except (OSError, subprocess.SubprocessError) as exc:
        clean_version, error = None, str(exc)
    return {'match': bool(server_version and clean_version == server_version),
            'clean_path': clean_path, 'cli': path, 'cli_version': clean_version,
            'server_cli': server_command[-1], 'server_version': server_version, 'error': error}


def main(argv=None):
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    try:
        spec = importlib.util.spec_from_file_location('binder', Path(__file__).with_name('git_tree_sweep_bb_cli.py'))
        binder = importlib.util.module_from_spec(spec)
        # This check also runs inside a read-only snapshot; don't create pycache.
        exec(compile(Path(spec.origin).read_bytes(), spec.origin, 'exec'), binder.__dict__)
        server = binder.command_for(binder.resolve(server_only=True))
        version = version_check(server)
        runs = json.loads(run([*server, 'automation', 'runs', 'auto_hukidoavox0',
                               '--project', PROJECT, '--limit', '30', '--json']))['runs']
        today = datetime.now(LOCAL).date()
        days = [today - timedelta(days=offset) for offset in (2, 1, 0)]
        results = assess(days, scheduled_invocations(runs, days), collect_reports(STATE, days),
                         collect_sizes(METRICS, days))
        print(json.dumps(dict(bb_version=version, **results), indent=2))
        return 1 if not version['match'] or results['alerts'] else 0
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(json.dumps({'error': str(exc)}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
