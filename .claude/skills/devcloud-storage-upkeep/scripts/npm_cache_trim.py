#!/usr/bin/env python3
"""Delete what npm downloaded and nobody used for 14 days; npm downloads it again when needed.

Default is a dry run; --execute deletes. Index files that name a deleted download go first: npm fails
on an index entry without its content, and fetches anew when both are gone.
"""
import argparse
import base64
import json
import os
from pathlib import Path
import sys
import time

IDLE = 14 * 86400


def files(root):
    for directory, _, names in os.walk(root):
        for name in names:
            path = os.path.join(directory, name)
            try:
                yield path, os.lstat(path)
            except FileNotFoundError:
                continue


def contents(cache, index_file):
    """The content files an index file names."""
    for line in Path(index_file).read_text(errors='replace').splitlines():
        try:
            integrity = json.loads(line.split('\t', 1)[1])['integrity']
        except (IndexError, ValueError, KeyError, TypeError):
            continue  # blank line, or an entry npm marked deleted
        for item in (integrity or '').split():
            algorithm, _, digest = item.partition('-')
            digest = base64.b64decode(digest.split('?')[0]).hex()
            yield os.path.join(cache, 'content-v2', algorithm, digest[:2], digest[2:4], digest[4:])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--cache', default=os.path.expanduser('~/.npm/_cacache'))
    args = parser.parse_args(argv)
    now = time.time()
    # relatime: reading a file updates its access time at least once a day.
    old = {path: info.st_blocks * 512 for path, info in files(os.path.join(args.cache, 'content-v2'))
           if now - max(info.st_atime, info.st_mtime) > IDLE}
    index = [path for path, _ in files(os.path.join(args.cache, 'index-v5'))
             if any(content in old or not os.path.exists(content) for content in contents(args.cache, path))]
    if args.execute:
        for path in [*index, *old]:
            Path(path).unlink(missing_ok=True)
    print(f'npm cache: {"deleted" if args.execute else "would delete"} {len(old)} downloads unused for 14 days '
          f'({sum(old.values()) / 2**30:.1f} GiB) and {len(index)} index files')
    return 0


if __name__ == '__main__':
    sys.exit(main())
