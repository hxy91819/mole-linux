#!/usr/bin/env python3
"""Preview BB Turbo cache groups idle for over 30 days. Use --execute to trim."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import time

CACHE = Path('/root/.cache/bb-turbo')
SUFFIXES = ('-meta.json', '-manifest.json', '.tar.zst')
IDLE = 30 * 86400


def turbo_running(proc=Path('/proc')):
    # A native turbo process also covers launches via pnpm and node wrappers.
    for pid in proc.iterdir():
        if not pid.name.isdecimal():
            continue
        try:
            if (pid / 'comm').read_bytes().strip() in (b'turbo', b'turborepo'):
                return True
            argv = (pid / 'cmdline').read_bytes().split(b'\0')
            if any(os.path.basename(arg) in (b'turbo', b'turbo.js') for arg in argv[:2]):
                return True
        except (FileNotFoundError, ProcessLookupError):
            if pid.exists():
                raise
    return False


def snapshot(fd, key, cutoff):
    group = {}
    for suffix in SUFFIXES:
        name = key + suffix
        try:
            s = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if (not stat.S_ISREG(s.st_mode) or s.st_nlink != 1
                or max(s.st_atime, s.st_mtime) >= cutoff):
            return None
        group[name] = (s.st_ino, s.st_ctime_ns, s.st_blocks * 512)
    return group


def trim(root, execute):
    result = dict(execute=execute, groups=0, allocated_bytes=0, skipped=None)
    if root.resolve() != root:
        raise ValueError('refusing redirected cache root')
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return dict(result, skipped='absent')
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if turbo_running():
            return dict(result, skipped='turbo active')
        cutoff = time.time() - IDLE
        keys = [name[:16] for name in os.listdir(fd)
                if re.fullmatch(r'[0-9a-f]{16}\.tar\.zst', name)]
        candidates = {key: group for key in keys if (group := snapshot(fd, key, cutoff))}
        for key, group in candidates.items():
            if execute:
                if turbo_running():
                    return dict(result, skipped='turbo active')
                if snapshot(fd, key, cutoff) != group:
                    continue
                # Invalidate the entry before removing the payload.
                for name in group:
                    os.unlink(name, dir_fd=fd)
            result['groups'] += 1
            result['allocated_bytes'] += sum(row[2] for row in group.values())
        return result
    finally:
        os.close(fd)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    print(json.dumps(trim(CACHE, parser.parse_args().execute)))
