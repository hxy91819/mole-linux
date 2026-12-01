#!/usr/bin/env python3
"""Delete Go build-cache entries that have not been used for 24 hours.

Default is a dry run. ``--execute`` unlinks. Only regular files named
``<64 hex>-a`` or ``<64 hex>-d`` inside the 256 hash buckets are eligible.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import fcntl
import signal
from pathlib import Path

# Go refreshes a cache entry's mtime to now when the entry is used and that
# mtime is already older than one hour (cmd/go/internal/cache, mtimeInterval).
# Keeping entries for 24 hours preserves day-to-day rebuild reuse while still
# pruning cold entries well after any running compile could need them.
MAX_AGE_SECONDS = 24 * 3600
ENTRY_NAME = re.compile(r"^[0-9a-f]{64}-[ad]$")
README_FIRST_LINE = "This directory holds cached build artifacts from the Go build system."
LINT_README_FIRST_LINE = "This directory holds cached build artifacts from golangci-lint."



def run(cmd, timeout=120):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def cache_directory():
    go = shutil.which("go")
    if not go:
        raise RuntimeError("go not found")
    result = run([go, "env", "GOCACHE"])
    path = result.stdout.strip()
    if result.returncode != 0 or not path:
        raise RuntimeError((result.stderr or result.stdout or "go env GOCACHE failed").strip()[:200])
    return os.path.realpath(path)


def lint_cache_directory():
    return os.path.realpath(os.path.expanduser("~/.cache/golangci-lint"))


def readme_ok(cache, expected=README_FIRST_LINE):
    try:
        with open(os.path.join(cache, "README"), "r", encoding="utf-8", errors="replace") as handle:
            line = handle.readline()
    except OSError:
        return False
    if line.endswith("\n"):
        line = line[:-1]
    if line.endswith("\r"):
        line = line[:-1]
    return line == expected


def cache_bytes(cache):
    result = run(["du", "-sx", "-B1", cache], timeout=1800)
    parts = result.stdout.split()
    if result.returncode != 0 or not parts:
        return None
    try:
        return int(parts[0])
    except ValueError:
        return None


def eligible(cache, now):
    """Return (path, size) for entries old enough to remove. Raise on an unreadable bucket."""
    found = []
    cutoff = now - MAX_AGE_SECONDS
    for index in range(256):
        directory = os.path.join(cache, f"{index:02x}")
        try:
            info = os.lstat(directory)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise RuntimeError(f"cannot read {directory}: {exc}") from exc
        if not stat.S_ISDIR(info.st_mode):
            continue  # a symlink bucket is not followed
        try:
            names = os.listdir(directory)
        except OSError as exc:
            raise RuntimeError(f"cannot read {directory}: {exc}") from exc
        for name in names:
            if ENTRY_NAME.match(name) is None:
                continue
            path = os.path.join(directory, name)
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise RuntimeError(f"cannot stat {path}: {exc}") from exc
            if not stat.S_ISREG(st.st_mode) or st.st_mtime >= cutoff:
                continue
            found.append(path)
    return found


def still_eligible(path, cutoff):
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RuntimeError(f"cannot stat {path}: {exc}") from exc
    if not stat.S_ISREG(st.st_mode) or st.st_mtime >= cutoff:
        return None
    return st.st_size


def trim_cache(cache, label, expected, args):
    try:
        if not readme_ok(cache, expected):
            with os.scandir(cache) as entries:
                if next(entries, None) is None:
                    if not args.quiet:
                        print(f"{label}: empty")
                    return 0
            raise RuntimeError("README missing or unexpected")
        now = time.time()
        paths = eligible(cache, now)
        deleted = 0
        deleted_bytes = 0
        if args.execute:
            cutoff = now - MAX_AGE_SECONDS
            for path in paths:
                size = still_eligible(path, cutoff)
                if size is None:
                    continue
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    continue
                deleted += 1
                deleted_bytes += size
        else:
            deleted = len(paths)
            deleted_bytes = 0
            for path in paths:
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    deleted_bytes += st.st_size
    except Exception as exc:
        print(f"{label}: {exc}", file=sys.stderr)
        return 1
    if not args.execute:
        if not args.quiet:
            print(f"{label}: would delete {deleted} files, {deleted_bytes} bytes")
        return 0
    if deleted == 0 and args.quiet:
        return 0
    size = cache_bytes(cache)
    if size is None:
        print(f"{label}: deleted {deleted} files, {deleted_bytes} bytes, cache unknown", file=sys.stderr)
        return 1
    if deleted or not args.quiet:
        print(f"{label}: deleted {deleted} files, {deleted_bytes} bytes, cache {size} bytes")
    return 0


def bazel_candidates(extra_roots):
    cache = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache') / 'bazel'
    roots = set(cache.glob('_bazel_*')) | set((Path.home() / '.cache/bazel').glob('_bazel_*'))
    roots.update(map(Path, extra_roots))
    for root in sorted(roots):
        if not root.is_absolute() or root.resolve() != root or not root.is_dir():
            continue
        for base in sorted(root.iterdir()):
            if base.name not in ('cache', 'install') and base.is_dir() and not base.is_symlink():
                if bazel_workspace_missing(base):
                    yield base


def bazel_workspace_missing(base):
    marker = base / 'DO_NOT_BUILD_HERE'
    try:
        with os.fdopen(os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return False
            value = handle.read(4097)
            if len(value) > 4096 or '\n' in value.strip() or '\0' in value:
                return False
            source = Path(value.strip())
    except (OSError, ValueError):
        return False
    if not source.is_absolute():
        return False
    try:
        source.lstat()
    except FileNotFoundError:
        return True
    return False


def bazel_processes(base, proc=Path('/proc')):
    """Return orphan workers; refuse servers and anything else using the base."""
    workers = []
    prefix = os.fsencode(str(base))
    def under(path):
        return path == prefix or path.startswith(prefix + b'/')
    for entry in proc.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            identity = (entry / 'stat').read_text().rsplit(')', 1)[1].split()
            if identity[0] in ('Z', 'X'):
                continue
            argv = (entry / 'cmdline').read_bytes().split(b'\0')
            links = [entry / 'cwd', entry / 'exe', entry / 'root', *(entry / 'fd').iterdir()]
            targets = []
            for link in links:
                try:
                    targets.append(os.fsencode(os.readlink(link)).removesuffix(b' (deleted)'))
                except FileNotFoundError:
                    targets.append(b'')
            for line in (entry / 'maps').read_bytes().splitlines():
                fields = line.split(None, 5)
                if len(fields) == 6:
                    targets.append(fields[5].removesuffix(b' (deleted)'))
            after = (entry / 'stat').read_text().rsplit(')', 1)[1].split()
        except (FileNotFoundError, ProcessLookupError):
            continue
        if identity[19] != after[19]:
            raise RuntimeError('process identity changed during Bazel scan')
        if (not any(under(path) for path in targets) and
                not any(under(arg.partition(b'=')[2] if arg.startswith(b'-') else arg) for arg in argv)):
            continue
        # Recognize explicit persistent workers and the Valdi TypeScript wrapper
        # (including its Node child), never arbitrary shells or Java servers.
        persistent = b'--persistent_worker' in argv and b'java' not in os.path.basename(targets[1])
        wrapper = os.path.basename(targets[1]) in (b'bash', b'node') and any(
            b'/ts_bin_wrapper' in arg and (under(arg) or arg.startswith(b'bazel-out/')) for arg in argv)
        if after[1] != '1' or not under(targets[0]) or not (persistent or wrapper):
            raise RuntimeError(f'Bazel base in use by PID {entry.name}')
        workers.append((int(entry.name), after[19]))
    return workers


def stop_bazel_workers(workers):
    fds = []
    try:
        for pid, started in workers:
            try:
                fd = os.pidfd_open(pid)
            except ProcessLookupError:
                continue
            fds.append(fd)
            try:
                fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
                if fields[19] != started or fields[1] != '1':
                    raise RuntimeError('Bazel worker identity changed')
                signal.pidfd_send_signal(fd, signal.SIGTERM)
            except (FileNotFoundError, ProcessLookupError):
                continue
        if fds:
            time.sleep(1)
        for fd in fds:
            try:
                signal.pidfd_send_signal(fd, signal.SIGKILL)
            except ProcessLookupError:
                pass
    finally:
        for fd in fds:
            os.close(fd)


def remove_bazel_base(base):
    # Refuse mounts (including same-device bind mounts) before changing modes.
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        mount = Path(re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), line.split()[4]))
        if mount.is_relative_to(base):
            raise RuntimeError(f'mount inside Bazel base: {mount}')
    # Detach the entire base while holding its owner lock, before unlinking
    # that lock. A new Bazel invocation can only create a different base.
    quarantine = Path(tempfile.mkdtemp(prefix='.bazel-retired-', dir=base.parent))
    retired = quarantine / base.name
    try:
        base.rename(retired)
    except OSError:
        quarantine.rmdir()
        raise
    # Unlink needs writable directories only. Do not chmod symlink targets or
    # files that Bazel could have hard-linked into a shared cache.
    try:
        def raise_error(error):
            raise error
        for _, _, _, fd in os.fwalk(retired, follow_symlinks=False, onerror=raise_error):
            os.fchmod(fd, os.fstat(fd).st_mode | stat.S_IWUSR)
        shutil.rmtree(retired)
        quarantine.rmdir()
    except OSError as error:
        raise RuntimeError(f'could not remove retired Bazel base {retired}: {error}') from error


def trim_bazel(args):
    failed = False
    for base in bazel_candidates(args.bazel_output_user_root):
        try:
            for path in (base, *base.parents):
                info = path.lstat()
                if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.geteuid())
                        or info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX):
                    raise RuntimeError('untrusted Bazel base or ancestor')
            before = base.stat()
            workers = bazel_processes(base)
            size = cache_bytes(str(base))
            if not args.execute:
                print(f'Bazel output base: would delete {base}, bytes={size}, orphan_workers={len(workers)}')
                continue
            # Bazel's workspace command lock is a POSIX advisory lock. Keep
            # it until deletion; do not create lock files in a preview.
            with os.fdopen(os.open(base / 'lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600), 'r+') as lock:
                if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
                    raise RuntimeError('invalid Bazel lock')
                fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB, 1)
                if not os.path.samestat(before, base.lstat()) or not bazel_workspace_missing(base):
                    raise RuntimeError('Bazel base or workspace changed')
                stop_bazel_workers(bazel_processes(base))
                if bazel_processes(base) or not bazel_workspace_missing(base):
                    raise RuntimeError('Bazel base became active')
                remove_bazel_base(base)
            print(f'Bazel output base: deleted {base}, bytes={size}, orphan_workers={len(workers)}')
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            failed = True
            print(f'Bazel output base: kept {base}: {exc}', file=sys.stderr)
    return int(failed)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Trim Go and golangci-lint build caches older than 24 hours.")
    parser.add_argument("--execute", action="store_true", help="unlink; default is a dry run")
    parser.add_argument("--quiet", action="store_true", help="silent unless files were deleted or a command failed")
    parser.add_argument('--bazel-output-user-root', action='append', default=[],
                        help='Also discover Bazel output bases under this custom output_user_root')
    args = parser.parse_args(argv)
    failed = False
    try:
        failed = trim_bazel(args) != 0
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Bazel output base: {exc}", file=sys.stderr)
        failed = True
    try:
        caches = [(cache_directory(), "go build cache", README_FIRST_LINE)]
        lint = lint_cache_directory()
        if os.path.lexists(lint):
            caches.append((lint, "golangci-lint cache", LINT_README_FIRST_LINE))
    except Exception as exc:
        print(f"build cache: {exc}", file=sys.stderr)
        return 1
    for cache, label, expected in caches:
        failed = trim_cache(cache, label, expected, args) != 0 or failed
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
