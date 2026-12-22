#!/usr/bin/env python3
"""Delete old test and release output, and DSH versions older than the previous one (user 2026-12-22).

/data/output: an entry nothing changed for 30 days goes, unless a process, service, scheduled job or
container uses it. One that holds a Git repository waits for devcloud_sweep.py to archive that first.
/opt/dsh-fork: the version `dsh` points to and the one before it stay; so does a newer one, which is
being installed. Default is a dry run; --execute deletes.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

IDLE = 30 * 86400
OUTPUT = Path('/data/output')
DSH = Path('/opt/dsh-fork')
DSH_COMMAND = Path('/root/.nvm/versions/node/v24.15.0/bin/dsh')
VERSION = re.compile(r'\d+\.\d+\.\d+.*-(\d{8})\.(\d+)')
PROC = Path('/proc')
JOBS = [Path(p) for p in ('/etc/systemd/system', '/root/.config/systemd/user', '/etc/crontab', '/etc/cron.d',
                          '/var/spool/cron', '/root/.bb/plugins/automations/scripts')]


def last_change(path):
    """The newest change to any file. ctime also dates files unpacked or moved with an old mtime."""
    newest = 0
    for directory, folders, names in os.walk(path):
        for name in names + [n for n in folders if os.path.islink(os.path.join(directory, n))]:
            info = os.lstat(os.path.join(directory, name))
            newest = max(newest, info.st_mtime, info.st_ctime)
    info = path.lstat()
    return newest or max(info.st_mtime, info.st_ctime)


def holds_git(path):
    return any('.git' in folders + names or 'HEAD' in names and {'objects', 'refs'} <= set(folders)
               for _, folders, names in os.walk(path))


def used_paths():
    """Text naming every path that processes, services, scheduled jobs and containers use."""
    found = []
    for task in PROC.iterdir():
        if not task.name.isdecimal() or int(task.name) == os.getpid():
            continue
        try:
            links = [task / 'cwd', task / 'exe', task / 'root', *(task / 'fd').iterdir()]
            found += [(task / 'cmdline').read_bytes().replace(b'\0', b'\n').decode(errors='replace'),
                      (task / 'maps').read_text(errors='replace')]
        except (FileNotFoundError, ProcessLookupError):
            continue  # it exited
        for link in links:
            try:
                found.append(os.readlink(link))
            except (FileNotFoundError, ProcessLookupError):
                continue
    for job in JOBS:
        for path in [job, *job.rglob('*')] if job.is_dir() else [job]:
            if path.is_file():
                found.append(path.read_text(errors='replace'))
    ids = subprocess.check_output(['docker', 'container', 'ls', '-aq'], text=True, timeout=60).split()
    if ids:
        for container in json.loads(subprocess.check_output(['docker', 'container', 'inspect', *ids], timeout=60)):
            found += [mount['Source'] for mount in container['Mounts']]
    return '\n'.join(found)


def in_use(path, used):
    return re.search(re.escape(str(path)) + r'(?![\w.-])', used) is not None


def old_outputs(used, now):
    for path in sorted(OUTPUT.iterdir()) if OUTPUT.is_dir() else []:
        if now - last_change(path) <= IDLE:
            continue
        yield path, ('in use' if in_use(path, used) else
                     'holds a Git repository' if holds_git(path) else None)


def old_dsh(used):
    def order(path):
        return tuple(map(int, VERSION.fullmatch(path.name).groups()))

    versions = sorted((p for p in DSH.iterdir() if p.is_dir() and VERSION.fullmatch(p.name)), key=order)
    current = DSH / DSH_COMMAND.resolve(strict=True).relative_to(DSH).parts[0]
    for path in versions[:max(versions.index(current) - 1, 0)]:
        yield path, 'in use' if in_use(path, used) else None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    args = parser.parse_args(argv)
    used, failed = used_paths(), False
    for path, reason in [*old_outputs(used, time.time()), *old_dsh(used)]:
        if reason:
            print(f'kept {path}: {reason}')
            continue
        size = int(subprocess.check_output(['du', '-sxk', path], text=True).split()[0]) / 2**20
        if args.execute:
            failed |= subprocess.run(['rm', '-rf', '--one-file-system', '--', path]).returncode != 0
        print(f'{"deleted" if args.execute else "would delete"} {path} ({size:.2f} GiB)')
    return int(failed)


if __name__ == '__main__':
    sys.exit(main())
