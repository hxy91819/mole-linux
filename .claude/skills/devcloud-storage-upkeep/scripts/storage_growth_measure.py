#!/usr/bin/env python3
"""Bounded per-root measurements, comparison and registered-source Top5."""
import argparse
import concurrent.futures
import fnmatch
from functools import lru_cache
from decimal import Decimal
import re
import json
import os
from pathlib import Path
import subprocess
import stat
import shutil
import time
from urllib.parse import urlsplit

OUT = Path(os.environ.get('MOLE_GROWTH_METRICS', '/var/lib/devcloud-storage-upkeep/metrics'))
RULES = Path(__file__).resolve().with_name('storage_growth_fingerprints.md')
PER_ROOT_SECONDS = 780
TOTAL_SECONDS = 840
WORKERS = 8
RETENTION_SECONDS = 30 * 86400
GIB = 1024 ** 3

BB_DATA = '/data/bb-data'
BB_STORAGE = BB_DATA + '/thread-storage'
GO_CACHE = '/root/.cache/go-build'
LINT_CACHE = '/root/.cache/golangci-lint'
BB_CI_CACHE = '/root/.cache/bb-ci'
BB_ROOTS = (BB_DATA, BB_STORAGE, 'bb:threads', 'bb:non-thread')
MONO2 = '/data/code/mono2'
MONO2_WORKTREES = MONO2 + '/.worktrees'
ROOT_STORAGE = '/data/root-storage-20260912'
ROOT_MIGRATED = '/data/root-migrated'
ROOT_MIGRATED_SESSIONS = ROOT_MIGRATED + '/agent-state/cursor/projects'
ROOT_MIGRATED_CHECKPOINTS = ROOT_MIGRATED + '/agent-state/bb-deployment-checkpoints'
ROOT_STORAGE_BRANCHES = frozenset(ROOT_STORAGE + suffix for suffix in (
    '', '/root', '/root/.acpx', '/root/.cursor', '/root/.local',
    '/root/.local/share', '/root/.local/share/cursor-agent',
    '/root/.local/share/pnpm', '/root/.local/share/zed'))
ROOT_STORAGE_WATCH = frozenset(ROOT_STORAGE + '/root/.local/share/' + leaf
                               for leaf in ('cursor-agent/versions', 'pnpm/store'))
SPLIT_ROOTS = ('/data/code', '/data/system-tmp')
CHILD_ROOTS = ('/root/.cache', ROOT_STORAGE, ROOT_MIGRATED)
DOCKER_TYPES = {'Images': 'docker:images', 'Containers': 'docker:containers',
                'Local Volumes': 'docker:volumes', 'Build Cache': 'docker:build-cache'}


def unknown(root, error):
    return {'root': root, 'status': 'unknown', 'error': str(error)}


def alert_exclusion(root):
    if root in ROOT_STORAGE_BRANCHES or root in (BB_DATA, BB_STORAGE, '/root/.bb/thread-storage', '/data/system-tmp', '/data/code', '/root/.cache', ROOT_MIGRATED, MONO2):
        return 'parent aggregate; alert on components'
    if root == 'docker:images':
        return 'Docker image retention is checked after cleanup'
    if root in (GO_CACHE, LINT_CACHE):
        return 'shared Go cache; daily check 2 owns size and age limits'
    if root == BB_CI_CACHE:
        return 'owner self-limited CI cache; daily check 6 owns size and workspace age limits'
    return None


def discover():
    roots, errors = [], []
    try:
        data = [str(p) for p in sorted(Path('/data').iterdir()) if str(p) != '/data/docker']
        first = ('/data/code', '/data/system-tmp', BB_DATA, ROOT_STORAGE, ROOT_MIGRATED)
        roots.extend([root for root in first if root in data])
        roots.extend(root for root in data if root not in first)
    except OSError as error:
        errors.append(unknown('/data', f'discovery: {error}'))
    roots.extend(('/var/tmp', '/root/.cache'))
    parent = '/root/.bb'
    try:
        roots.extend(str(p) for p in sorted(Path(parent).iterdir()))
    except OSError as error:
        errors.append(unknown(parent, f'discovery: {error}'))
    return list(dict.fromkeys(roots)), errors



def fingerprints(path=RULES):
    """Read the table packaged from storage-rules alongside this script."""
    text = path.read_text()
    section = text.split('<!-- growth-fingerprints -->', 1)[1].split('<!-- /growth-fingerprints -->', 1)[0]
    rows = []
    for line in section.splitlines():
        if line.startswith('| `'):
            pattern, owner = [p.strip().strip('`') for p in line.strip('|').split('|')]
            rows.append((pattern, owner))
    if not rows:
        raise ValueError('storage-rules has no growth fingerprints')
    return rows


PROJECT_SOURCE_CACHE = None


def project_source_owner(root):
    """Attribute live BB project sources without hard-coded project paths."""
    global PROJECT_SOURCE_CACHE
    if not root.startswith('/data/code/'):
        return None
    if PROJECT_SOURCE_CACHE is None:
        PROJECT_SOURCE_CACHE = {}
        cli = os.environ.get('BB_CLI') or shutil.which('bb')
        if cli:
            try:
                result = subprocess.run([cli, 'project', 'list', '--json'],
                                        capture_output=True, text=True, timeout=10, check=True)
                projects = json.loads(result.stdout)
                for project in projects if isinstance(projects, list) else []:
                    name = project.get('name') or project.get('id') or 'unknown'
                    for source in project.get('sources', []):
                        path = source.get('path') if isinstance(source, dict) else None
                        if path and path.startswith('/data/code/'):
                            PROJECT_SOURCE_CACHE[os.path.realpath(path)] = (
                                f'BB project {name} ({project.get("id", "unknown")}) source')
            except Exception:
                pass
    return PROJECT_SOURCE_CACHE.get(os.path.realpath(root))


CODE_ROOT = '/data/code'


@lru_cache(maxsize=None)
def clone_owner(path):
    # Require a checkout's own .git directory, never inherit an ancestor's
    # remote or treat a linked gitfile as a standalone clone.
    marker = Path(path) / '.git'
    if not marker.is_dir() or marker.is_symlink() or Path(path).is_symlink():
        return None
    try:
        raw = subprocess.run(['git', '-C', path, 'config', '--local', '--get', 'remote.origin.url'],
                             capture_output=True, text=True, check=True, timeout=1).stdout.strip()
        if '://' in raw:
            url = urlsplit(raw)
            host, repo = url.hostname, url.path
        else:
            match = re.fullmatch(r'(?:[^@/:]+@)?([^/:]+):([^\s]+)', raw)
            host, repo = match.groups() if match else (None, '')
        repo = repo.strip('/').removesuffix('.git')
        if host and re.fullmatch(r'[a-zA-Z0-9.-]+', host) and re.fullmatch(r'[\w./~-]+', repo):
            return f'git clone {host.lower()}/{repo}'
    except (ValueError, OSError, subprocess.SubprocessError):
        pass
    return None


@lru_cache(maxsize=None)
def linked_common_owner(path):
    """Return the owner of a linked worktree from Git's common directory.

    A linked checkout can live anywhere (including a shared `/data/code/.worktrees`
    bucket), so its filesystem parent is not an ownership boundary. Git's
    `--git-common-dir` is the authoritative link back to the primary checkout.
    """
    try:
        marker = Path(path) / '.git'
        if not marker.is_file() or marker.is_symlink() or Path(path).is_symlink():
            return None
        common = subprocess.run(
            ['git', '-C', path, 'rev-parse', '--path-format=absolute', '--git-common-dir'],
            capture_output=True, text=True, check=True, timeout=2).stdout.strip()
        common_path = Path(common).resolve(strict=True)
        if common_path.name != '.git' or not common_path.is_dir():
            return None
        primary = str(common_path.parent)
        return project_source_owner(primary) or clone_owner(primary)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def linked_bucket_owner(path):
    """Attribute a `.worktrees` bucket when its children are linked checkouts."""
    bucket = Path(path)
    if bucket.name != '.worktrees' or not bucket.is_dir() or bucket.is_symlink():
        return None
    owners = set()
    try:
        for child in bucket.iterdir():
            if child.is_dir() and not child.is_symlink():
                value = linked_common_owner(str(child))
                if value:
                    owners.add(value)
    except OSError:
        return None
    return owners.pop() if len(owners) == 1 else None


def code_checkout_owner(root):
    linked = linked_common_owner(root) or linked_bucket_owner(root)
    if linked:
        return linked + ' 的 linked worktrees'
    path = Path(root)
    parent = path.parent if path.name == '.worktrees' else path
    if str(parent.parent) != CODE_ROOT:
        return None
    source = project_source_owner(str(parent)) or clone_owner(str(parent))
    return (source + ' 的 linked worktrees' if path != parent else source) if source else None


def owner(root, rules):
    static = next((name for pattern, name in rules if fnmatch.fnmatchcase(root, pattern)), None)
    return static or code_checkout_owner(root) or 'unknown'


def fingerprint_coverage(rows, rules):
    # Require the fingerprint to actually win the first-match attribution.
    matched = {next((pattern for pattern, _ in rules if fnmatch.fnmatchcase(row['root'], pattern)), None)
               for row in rows}
    unmatched = [pattern for pattern, _ in rules if pattern not in matched]
    return {'missing_exact': [pattern for pattern in unmatched if not any(c in pattern for c in '*?[')],
            'unmatched_globs': [pattern for pattern in unmatched if any(c in pattern for c in '*?[')]}


def vanished_du_notes(root, command, result):
    if not command or command[0] != 'du' or result.returncode <= 0:
        return None
    lines = result.stderr.splitlines()
    pattern = r'du: cannot (?:access|read directory|stat) .+: No such file or directory'
    if not lines or any(re.fullmatch(pattern, line) is None for line in lines):
        return None
    try:
        if '--null' in command or '-0' in command:
            totals = du_sizes(result.stdout)
            if root not in totals:
                return None
        else:
            size, separator, path = result.stdout.rstrip('\n').partition('\t')
            if not separator or path != root or re.fullmatch(r'[0-9]+', size) is None:
                return None
    except ValueError:
        return None
    return {'vanished': len(lines), 'vanished_examples': lines[:5]}


def du_notes(row):
    return {key: row[key] for key in ('vanished', 'vanished_examples') if key in row}


def probe(root, command, deadline):
    budget = min(PER_ROOT_SECONDS, deadline - time.monotonic())
    if budget <= 0:
        return unknown(root, 'total budget exhausted')
    started = time.monotonic()
    try:
        result = subprocess.run(['ionice', '-c3', *command], capture_output=True,
                                text=True, timeout=budget,
                                env={**os.environ, 'LC_ALL': 'C'} if command[0] == 'du' else None)
        notes = vanished_du_notes(root, command, result) if result.returncode else None
        if result.returncode and notes is None:
            row = unknown(root, result.stderr[-2000:] or f'exit {result.returncode}')
        else:
            row = {'root': root, 'status': 'ok', 'output': result.stdout, **(notes or {})}
    except subprocess.TimeoutExpired:
        row = {'root': root, 'status': 'timeout', 'error': f'du timeout: {root}'}
    except (OSError, subprocess.SubprocessError) as error:
        row = unknown(root, error)
    row['elapsed_seconds'] = round(time.monotonic() - started, 3)
    return row


def measure(root, deadline):
    if deadline <= time.monotonic():
        return unknown(root, 'total budget exhausted')
    if root == 'docker system df':
        return probe(root, ['docker', 'system', 'df', '--format', '{{json .}}'], deadline)
    try:
        metadata = os.lstat(root)
        if not stat.S_ISDIR(metadata.st_mode):
            return {'root': root, 'status': 'ok', 'bytes': metadata.st_blocks * 512}
        row = probe(root, ['du', '-sx', '-B1', '--', root], deadline)
        if row['status'] == 'ok':
            size = int(row.pop('output').split()[0])
            if size < 0:
                raise ValueError('negative size')
            row['bytes'] = size
        return row
    except (OSError, ValueError, IndexError) as error:
        return unknown(root, error)


def du_sizes(output):
    sizes = {}
    for record in output.split('\0'):
        if not record:
            continue
        size, separator, path = record.partition('\t')
        if not separator or re.fullmatch(r'[0-9]+', size) is None:
            raise ValueError('invalid du record')
        sizes[path] = int(size)
    return sizes


def measure_children(root, deadline):
    # These roots still use one physical walk to deduplicate inodes.
    depth = 5 if root == ROOT_STORAGE else 1
    branches = ROOT_STORAGE_BRANCHES if root == ROOT_STORAGE else {root}
    row = probe(root, ['du', '-ax', '-B1', f'--max-depth={depth}', '--null', '--', root], deadline)
    if row['status'] != 'ok':
        return [unknown(root, row['error'])]
    try:
        sizes = du_sizes(row['output'])
        if root not in sizes:
            raise ValueError('du parent summary missing')
        return [{'root': path, 'status': 'ok', 'bytes': size,
                 'parent': root if path != root else None,
                 'elapsed_seconds': row['elapsed_seconds'],
                 **(du_notes(row) if path == root else {})}
                for path, size in sizes.items()
                if path == root or str(Path(path).parent) in branches]
    except (ValueError, KeyError) as error:
        return [unknown(root, error)]


def split_targets(root, rules):
    # Include plain files and symlinks: measure() accounts for their own blocks.
    children = sorted(str(path) for path in Path(root).iterdir())
    nested = [pattern for pattern, _ in rules if pattern.startswith(root + '/')
              and '/' in pattern[len(root) + 1:] and not any(c in pattern for c in '*?[')
              and os.path.isdir(pattern)]
    if root == CODE_ROOT:
        nested += [str(worktrees) for path in children if code_checkout_owner(path)
                   and (worktrees := Path(path) / '.worktrees').is_dir() and not worktrees.is_symlink()]
    return sorted(set(children + nested), key=lambda path: (owner(path, rules) == 'unknown', path))


def summarize_split(root, rows, started, own_bytes):
    rows.sort(key=lambda row: row['root'])
    for row in rows:
        row['parent'] = root
    failures = [row['root'] for row in rows if row['status'] != 'ok']
    # Nested fingerprint rows are observations inside their direct child,
    # never add them to the parent's sum.
    size = sum(row['bytes'] for row in rows
               if row['status'] == 'ok' and str(Path(row['root']).parent) == root)
    parent = {'root': root, 'parent': None, 'status': 'partial' if failures else 'ok',
              'bytes': size + own_bytes, 'elapsed_seconds': round(time.monotonic() - started, 3)}
    if failures:
        parent['incomplete_children'] = failures
    return [parent, *rows]


def measure_root_migrated(deadline):
    """Measure Cursor sessions and deployment checkpoints from one bounded walk."""
    row = probe(ROOT_MIGRATED, ['du', '-ax', '-B1', '--max-depth=8', '--null', '--', ROOT_MIGRATED], deadline)
    if row['status'] != 'ok':
        return [unknown(ROOT_MIGRATED, row['error'])]
    try:
        sizes = du_sizes(row['output'])
        session_prefix = ROOT_MIGRATED_SESSIONS + '/'
        session_bytes = sum(size for path, size in sizes.items()
                            if re.fullmatch(session_prefix + r'[^/]+/sdk-agent-store/[^/]+/agents', path))
        values = {
            ROOT_MIGRATED_SESSIONS: session_bytes,
            ROOT_MIGRATED_CHECKPOINTS: sizes.get(ROOT_MIGRATED_CHECKPOINTS),
        }
        if any(value is None for value in values.values()):
            raise ValueError('root-migrated child summary missing')
        return [{'root': path, 'status': 'ok', 'bytes': size, 'parent': ROOT_MIGRATED,
                 'elapsed_seconds': row['elapsed_seconds']} for path, size in values.items()]
    except (ValueError, KeyError) as error:
        return [unknown(ROOT_MIGRATED, error)]


def split_bb_output(output, thread_dirs):
    sizes = du_sizes(output)
    total = sizes[BB_STORAGE]
    direct = {path: size for path, size in sizes.items() if str(Path(path).parent) == BB_STORAGE}
    threads = {path: size for path, size in direct.items() if Path(path).name in thread_dirs}
    thread_bytes = sum(threads.values())
    values = {BB_DATA: sizes[BB_DATA], BB_STORAGE: total,
              'bb:threads': thread_bytes, 'bb:non-thread': total - thread_bytes}
    if any(value < 0 for value in values.values()):
        raise ValueError('inconsistent thread-storage totals')
    rows = [{'root': root, 'status': 'ok', 'bytes': size} for root, size in values.items()]
    for row in rows:
        if row['root'] == 'bb:threads':
            row.update(path=BB_STORAGE, entries=len(threads))
        elif row['root'] == 'bb:non-thread':
            row.update(path=BB_STORAGE, entries=len(direct) - len(threads))
    return rows


def measure_bb_data(deadline):
    # One physical walk supplies both parents and the two thread-storage components.
    row = probe(BB_DATA, ['du', '-ax', '-B1', '--max-depth=2', '--null', '--', BB_DATA], deadline)
    if row['status'] != 'ok':
        return [unknown(root, row['error']) for root in BB_ROOTS]
    try:
        with os.scandir(BB_STORAGE) as entries:
            threads = {entry.name for entry in entries
                       if entry.name.startswith('thr_') and entry.is_dir(follow_symlinks=False)}
        rows = split_bb_output(row['output'], threads)
        for item in rows:
            item['elapsed_seconds'] = row['elapsed_seconds']
            if item['root'] == BB_DATA:
                item.update(du_notes(row))
        return rows
    except (OSError, ValueError, KeyError) as error:
        return [unknown(root, error) for root in BB_ROOTS]


def docker_bytes(value):
    match = re.fullmatch(r'(\d+(?:\.\d+)?)\s*([kKMGTPE]?i?B)', value)
    if not match:
        raise ValueError(f'invalid Docker size: {value}')
    unit = match[2]
    powers = {'B': 0, 'KB': 1, 'MB': 2, 'GB': 3, 'TB': 4, 'PB': 5, 'EB': 6}
    power = powers[unit.replace('i', '').upper()]
    return int(Decimal(match[1]) * (1024 if 'i' in unit else 1000) ** power)


def split_docker_output(row):
    if row['status'] != 'ok':
        return [unknown(root, row['error']) for root in DOCKER_TYPES.values()]
    try:
        data = [json.loads(line) for line in row['output'].splitlines() if line.strip()]
        by_type = {item['Type']: item for item in data}
        rows = []
        for kind, root in DOCKER_TYPES.items():
            if kind not in by_type:
                rows.append(unknown(root, f'Docker category missing: {kind}'))
                continue
            item = by_type[kind]
            result = {'root': root, 'status': 'ok', 'bytes': docker_bytes(item['Size'])}
            for name in ('TotalCount', 'Active'):
                if name in item:
                    result[name] = int(item[name])
            rows.append(result)
        return rows
    except (ValueError, KeyError, TypeError) as error:
        return [unknown(root, error) for root in DOCKER_TYPES.values()]


def measure_job(root, deadline):
    if root in SPLIT_ROOTS:
        return collect([root], deadline)
    if root == ROOT_MIGRATED:
        return measure_root_migrated(deadline)
    if root in CHILD_ROOTS:
        return measure_children(root, deadline)
    if root == BB_DATA:
        return measure_bb_data(deadline)
    row = measure(root, deadline)
    return split_docker_output(row) if root == 'docker system df' else [row]


def collect(roots, deadline):
    split, errors, jobs = {}, [], []
    rules = fingerprints() if any(root in SPLIT_ROOTS for root in roots) else []
    for root in roots:
        if root not in SPLIT_ROOTS:
            jobs.append((1, root, root, measure_job))
            continue
        try:
            own = os.lstat(root).st_blocks * 512
            targets = split_targets(root, rules)
        except OSError as error:
            errors.append(unknown(root, f'discovery: {error}'))
            continue
        split[root] = (time.monotonic(), own, [])
        jobs.extend((0 if owner(path, rules) != 'unknown' else 2, root, path, measure)
                    for path in targets)
    # Registered children go first across both split roots. Use one pool for
    # every du; an outer root must never start another pool of IO workers.
    jobs.sort(key=lambda job: job[0])
    pending = {root: 0 for root in split}
    for _, root, _, _ in jobs:
        if root in pending:
            pending[root] += 1
    with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {pool.submit(fn, path, deadline): root for _, root, path, fn in jobs}
        rows = errors
        for future in concurrent.futures.as_completed(futures):
            root = futures[future]
            result = future.result()
            if root in split:
                if result.get('error') == 'total budget exhausted':
                    result.update(status='timeout')
                split[root][2].append(result)
                pending[root] -= 1
                if pending[root] == 0:
                    started, own, items = split[root]
                    rows.extend(summarize_split(root, items, started, own))
            else:
                rows.extend(result)
        for root, (started, own, items) in split.items():
            if not items:
                rows.extend(summarize_split(root, items, started, own))
    return sorted(rows, key=lambda row: row['root'])


def load_history(directory, before_ts):
    # Select by sample time rather than mtime/name; latest and its dated copy are one sample.
    newest = {}
    paths = sorted(directory.glob('*.json'), key=lambda p: p.name == 'latest.json')
    for path in paths:
        sample = json.loads(path.read_text())
        stamp = sample['ts']
        if stamp >= before_ts or stamp < before_ts - RETENTION_SECONDS:
            continue
        newest[stamp] = sample
        if len(newest) > 2:
            del newest[min(newest)]
    return [newest[stamp] for stamp in sorted(newest, reverse=True)]


def assess_growth(rows, history):
    prior = [{row['root']: row for row in sample.get('rows', [])} for sample in history[:2]]
    for row in rows:
        values = []
        for item in [row, *(sample.get(row['root'], {}) for sample in prior)]:
            if item.get('status') != 'ok' or 'bytes' not in item:
                break
            values.append(item['bytes'])
        row['history_samples'] = len(values)
        row['growth_total_bytes'] = values[0] - values[-1] if len(values) == 3 else None
        if row.get('alert_excluded'):
            result = 'excluded'
        elif not values:
            result = 'unmeasured'
        elif row['owner'] != 'unknown' and row['root'] not in ROOT_STORAGE_WATCH:
            result = 'daily_checked' if len(values) >= 2 else 'insufficient_samples'
        elif len(values) < 3:
            result = 'insufficient_samples'
        elif not values[2] < values[1] < values[0]:
            result = 'not_continuous_growth'
        elif row['growth_total_bytes'] < 3 * GIB:
            result = 'below_continuous_threshold'
        else:
            result = 'continuous_threshold_met'
        row['growth_status'] = result


def compare(rows, previous, now):
    before = {row['root']: row for row in previous.get('rows', [])}
    interval = now - previous.get('ts', now)
    compared = []
    for row in rows:
        if row['status'] != 'ok' or 'bytes' not in row:
            continue
        old = before.get(row['root'])
        new = old is None
        # An explicit failed measurement remains unknown, never a synthetic zero.
        if not new and (interval <= 0 or old.get('status') != 'ok' or 'bytes' not in old):
            continue
        old_bytes = 0 if new else old['bytes']
        delta = row['bytes'] - old_bytes
        compared.append({'root': row['root'], 'owner': row['owner'],
                         'alert_excluded': row.get('alert_excluded'),
                         'baseline': 'new' if new else 'measured', 'previous_bytes': old_bytes,
                         'history_samples': row.get('history_samples'),
                         'growth_status': row.get('growth_status'),
                         'growth_total_bytes': row.get('growth_total_bytes'),
                         'delta_bytes': delta,
                         'daily_bytes': round(delta * 86400 / interval) if interval > 0 else None})
    positive = sorted((r for r in compared if r['delta_bytes'] > 0),
                      key=lambda row: (-(row['daily_bytes'] if row['daily_bytes'] is not None
                                        else row['delta_bytes']), row['root']))
    return compared, positive[:5]


def is_alert(row):
    if row['alert_excluded'] or row['baseline'] != 'measured' or row['delta_bytes'] <= 0:
        return False
    if row['owner'] == 'unknown':
        return row['growth_status'] == 'continuous_threshold_met'
    if row['root'] in ROOT_STORAGE_WATCH and row['growth_status'] == 'continuous_threshold_met':
        return True
    return row['daily_bytes'] is not None and row['daily_bytes'] > 20 * GIB


def atomic_write(path, payload):
    scratch = path.with_suffix('.tmp')
    try:
        scratch.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n')
        scratch.replace(path)
    finally:
        scratch.unlink(missing_ok=True)


def retain(directory, now):
    for path in directory.glob('*.json'):
        if path.name == 'latest.json':
            continue
        # Age belongs to the sample, independent of copy/restore mtime.
        data = json.loads(path.read_text())
        if data['ts'] < now - RETENTION_SECONDS:
            path.unlink()


def main(argv=None):
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    clone_owner.cache_clear()
    started = time.monotonic()
    deadline = started + TOTAL_SECONDS
    roots, rows = discover()
    rules = fingerprints()
    history = load_history(OUT, time.time())
    previous = history[0] if history else {}
    rows += collect(['docker system df', *roots], deadline)
    for row in rows:
        row['owner'] = owner(row['root'], rules)
        row['alert_excluded'] = alert_exclusion(row['root'])
    now = time.time()
    assess_growth(rows, history)
    comparisons, top5 = compare(rows, previous, now)
    alerts = [row for row in comparisons if is_alert(row)]
    top_unknown = [row for row in rows if row['status'] == 'unknown' and
                   (row['root'] == '/data' or
                    (row['root'].startswith('/data/') and row['root'].count('/') == 2))]
    docker_unknown = [row for row in rows if row['root'] in DOCKER_TYPES.values() and row['status'] == 'unknown']
    if docker_unknown:
        top_unknown.append({'root': '/data/docker', 'error': 'Docker category measurements incomplete',
                            'categories': docker_unknown})
    timeouts = [row for row in rows if row['status'] == 'timeout']
    out = {'schema_version': 3, 'history_sample_count': 1 + len(history),
           'history_ts': [sample['ts'] for sample in history],
           'insufficient_history_count': sum(
               row['owner'] == 'unknown' and row['growth_status'] == 'insufficient_samples' for row in rows),
           'data_top_unknown': top_unknown, 'ts': now, 'previous_ts': previous.get('ts'),
           'interval_seconds': now - previous['ts'] if previous else None,
           'elapsed_seconds': round(time.monotonic() - started, 3),
           'rows': rows, 'comparisons': comparisons, 'top5': top5, 'alerts': alerts,
           'fingerprint_coverage': fingerprint_coverage(rows, rules),
           'unknown_count': sum(row['status'] == 'unknown' for row in rows),
           'timeout_count': len(timeouts),
           'timeouts': [{'root': row['root'], 'error': row['error']} for row in timeouts]}
    OUT.mkdir(parents=True, exist_ok=True)
    atomic_write(OUT / (time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(now)) + '.json'), out)
    atomic_write(OUT / 'latest.json', out)
    retain(OUT, now)
    print(f"growth: roots={len(rows)} unknown={out['unknown_count']} "
          f"data_top_unknown={len(top_unknown)} elapsed={out['elapsed_seconds']}s compared={len(comparisons)} top5={len(top5)} alerts={len(alerts)}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
