#!/usr/bin/env python3
"""Keep the latest BB upgrade backup and its rollback package."""
import json
import os
import re
import shutil
import stat
import subprocess
import time
from pathlib import Path

PACKAGE = re.compile(r'bb-fork-v[\w.-]+-linux-x64')
BUILD = r'20\d{6}\.\d+'
CUTOVER = rf'(?:{BUILD}|fork-v[\w-]+)'  # fork-v...: BB's own updater since 2026-12-21
RECEIPT = re.compile(rf'cutover-({CUTOVER})\.result\.json')
ROLLBACK = re.compile(rf'(?:cli-(?:backup|before)-{CUTOVER}|bb\.db\.pre-{BUILD}|zz-release-package\.conf\.fork-v[\w.-]+)')
STATE = re.compile(rf'(?:{BUILD}|20\d{{6}}T\d{{6}}Z)')
MAINT = re.compile(r'upgrade-20\d{6}(?:[-.]\d+)*')
RELEASE = re.compile(r'(?:\.thread-search-release-[\w-]+|database-backup(?:[-.][\w.-]+)?)')


def children(root):
    try:
        return list(root.iterdir())
    except FileNotFoundError:
        return []


def stamp(path):
    info = path.lstat()
    return info.st_mtime_ns, info.st_dev, info.st_ino, info.st_mode


def paths_in_wrapper(path, opt):
    resolved = path.resolve(strict=True)
    if resolved.is_relative_to(opt) and PACKAGE.fullmatch(resolved.relative_to(opt).parts[0]):
        return {opt / resolved.relative_to(opt).parts[0]}
    return {opt / name for name in re.findall(
        re.escape(str(opt)) + r'/(bb-fork-v[\w.-]+-linux-x64)/', resolved.read_text())}


def loose_backups(home, data):
    """Backups in folders that hold nothing else: folders, database files and archives."""
    roots = (home / '.bb-backups', data / 'bb-backups', data / 'bb-cutover-backups')
    return [p for root in roots for p in children(root) if not p.name.startswith('.')] + [
        p for p in children(home) if re.fullmatch(r'bb-upgrade-20\d{6}', p.name)]


def has_database(path):
    if path.is_dir():
        return any(path.glob('*.db*')) or any(path.glob('*/bb.db*'))
    return bool(re.search(r'\.(db|tar)\b', path.name)) and path.suffix != '.sha256'


def current_package(home, opt):
    pid = subprocess.check_output(['/usr/bin/systemctl', 'show', 'bb-dev-server.service',
                                  '-p', 'MainPID', '--value'], text=True, timeout=10).strip()
    if not pid.isdecimal() or pid == '0':
        raise ValueError('BB service MainPID is unavailable')
    exe = Path(os.readlink(f'/proc/{pid}/exe')).resolve(strict=True)
    if not exe.is_relative_to(opt):
        raise ValueError('BB executable is outside the known package root')
    package = opt / exe.relative_to(opt).parts[0]
    if not PACKAGE.fullmatch(package.name):
        raise ValueError('BB executable has no recognized package')
    wrapper = home / '.local/bin/bb'
    launchers = paths_in_wrapper(wrapper, opt)
    # The host shim can delegate to installed machine launchers.
    for launcher in (home / '.bb-machines').glob('*/npm/bin/bb'):
        launchers |= paths_in_wrapper(launcher, opt)
    if package not in launchers:
        raise ValueError('BB CLI and running service do not agree')
    return package, launchers


def inventory(home, active, *, whole_legacy=False, data=Path('/data')):
    base = home / '.local'
    opt = base / 'opt/bb'
    maint = base / 'share/bb/maintenance'
    rollback = opt / 'rollback'
    current, launchers = active(home, opt)
    receipts = [p for p in children(opt) if RECEIPT.fullmatch(p.name)]
    if not receipts:
        raise ValueError('No BB cutover receipt')
    receipt = max(receipts, key=lambda p: (stamp(p)[0], p.name))
    record = json.loads(receipt.read_text())
    generation = RECEIPT.fullmatch(receipt.name)[1]
    if record.get('cutoverId', generation) != generation:
        raise ValueError('BB cutover receipt generation mismatch')
    rollback_cli = [p for p in children(rollback) if p.name in
                    (f'cli-backup-{generation}', f'cli-before-{generation}')]
    previous = paths_in_wrapper(rollback_cli[0] / 'machine', opt) if len(rollback_cli) == 1 else set()
    if len(previous) != 1 or 'oldDir' in record and previous != {Path(record['oldDir'])}:
        raise ValueError('Current BB rollback CLI does not prove the rollback package')
    [old] = previous
    # BB's own updater writes targetDir and leaves the old package to the rollback CLI.
    if (record['status'] != 'succeeded' or Path(record.get('newDir') or record['targetDir']) != current
            or old == current or old.resolve(strict=True) != old or not old.is_dir()):
        raise ValueError('Latest BB cutover receipt does not prove the running and rollback packages')

    backups = [p for root in (base / 'state/bb-cutover', base / 'state/bb-upgrades')
               for p in children(root) if STATE.fullmatch(p.name)]
    backups += [p for p in children(maint) if MAINT.fullmatch(p.name)]
    legacy = maint / 'upgrades'
    if whole_legacy and legacy.is_dir():
        backups.append(legacy)
    else:
        backups += [p for p in children(legacy) if re.fullmatch(r'20\d{6}-\d{4}(?:-r\d+)?', p.name)]
    backups += [p for p in children(opt) if RELEASE.fullmatch(p.name)]
    backups = [p for p in backups if stat.S_ISDIR(stamp(p)[3])]
    backups += loose_backups(home, data)
    # Only something that holds the database can be the one backup to keep.
    whole = [p for p in backups if has_database(p)]
    if not whole:
        raise ValueError('No BB upgrade data backup found')
    latest = max(whole, key=lambda p: (stamp(p)[0], str(p)))
    cutoff = stamp(receipt)[0]
    if stamp(latest)[0] >= cutoff:
        raise ValueError('Latest BB backup is newer than the completed cutover')
    packages = [p for p in children(opt) if PACKAGE.fullmatch(p.name)]
    rollback_artifacts = [p for p in children(rollback) if ROLLBACK.fullmatch(p.name)]
    # A database file's -wal, -shm and checksum belong to it.
    same = [p for p in backups if p.parent == latest.parent and latest.is_file()
            and p.name.split('.')[0] == latest.name.split('.')[0]]
    keep = {latest, *same, old, current, *launchers, *rollback_cli}
    candidates = set(backups + packages + rollback_artifacts) - keep
    return keep, candidates, cutoff


def references(path, proc):
    for task in proc.iterdir():
        if not task.name.isdecimal():
            continue
        try:
            links = [task / 'cwd', task / 'exe', *(task / 'fd').iterdir()]
        except (FileNotFoundError, ProcessLookupError):
            continue
        for link in links:
            try:
                target = Path(os.readlink(link).removesuffix(' (deleted)'))
            except (FileNotFoundError, ProcessLookupError):
                continue
            if target.is_relative_to(path):
                return f'PID {task.name} {link.relative_to(task)}'
    return None


def run(home=Path('/root'), *, execute=False, active=current_package, proc=Path('/proc'), only=None,
        data=Path('/data')):
    whole_legacy = only is not None
    deadline = time.monotonic() + (600 if whole_legacy else 75)
    keep, candidates, cutoff = inventory(home, active, whole_legacy=whole_legacy, data=data)
    if only is not None:
        candidates &= only
    report = {'mode': 'execute' if execute else 'preview',
              'kept': sorted(map(str, keep)), 'items': []}
    for path in sorted(candidates):
        row = {'path': str(path), 'result': 'deferred', 'bytes': None}
        report['items'].append(row)
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError('BB upgrade retention budget reached')
            before = stamp(path)
            if path.resolve(strict=True) != path or not (stat.S_ISDIR(before[3]) or stat.S_ISREG(before[3])):
                raise ValueError('Not a physical backup directory or file')
            size = subprocess.check_output(['/usr/bin/du', '-sxB1', '--', path],
                                           timeout=min(20, remaining), text=True)
            row['bytes'] = int(size.split(maxsplit=1)[0])
            if before[0] >= cutoff:
                raise ValueError('Path was updated at or after the latest completed cutover')
            if ref := references(path, proc):
                raise ValueError(ref)
            mounts = (proc / 'self/mountinfo').read_text().splitlines()
            if any(Path(re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), m.split()[4]))
                   .is_relative_to(path) for m in mounts):
                raise ValueError('Contains a mount')
            if execute:
                now_keep, now_candidates, now_cutoff = inventory(home, active, whole_legacy=whole_legacy, data=data)
                if (now_keep != keep or now_cutoff != cutoff or path not in now_candidates
                        or stamp(path) != before or path.resolve(strict=True) != path):
                    raise ValueError('BB references or candidate changed during review')
                if time.monotonic() >= deadline:
                    raise ValueError('BB upgrade retention budget reached')
                # SAFE: owner-approved BB backup/package, identity and live references rechecked.
                if stat.S_ISDIR(before[3]):
                    shutil.rmtree(path)
                else:
                    path.unlink()
            row['result'] = 'removed' if execute else 'ready'
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            row['reason'] = str(exc)
    report['removed_bytes'] = sum(r['bytes'] for r in report['items'] if r['result'] == 'removed')
    return report
