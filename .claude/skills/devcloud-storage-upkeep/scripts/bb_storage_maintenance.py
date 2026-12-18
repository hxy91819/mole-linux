#!/usr/bin/env python3
"""Inventory local BB storage and apply only candidates proven safe by its API."""
import argparse
import importlib.util
import json
import os
import re
import stat
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

SCAN_SECONDS = 600


def bb_call(command, *args):
    result = subprocess.run([*command, *args], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(result.stdout)


def local_host(call):
    matches = [host['id'] for host in call('machine', 'list', '--all', '--json')
               if host['type'] == 'persistent' and host['status'] == 'connected'
               and 'machineProviderId' in host and host['machineProviderId'] is None]
    if len(matches) != 1:
        raise ValueError('BB server host is missing or ambiguous')
    return matches[0]


def fresh_report(call, host, *, clock=time.monotonic, pause=time.sleep):
    policy = call('storage', 'retention')['policy']
    # The scan itself can otherwise trigger retention-owned developer cleanup.
    if policy.get('deleteDevDataOnCheckoutRemoval') is not False:
        raise ValueError('BB rescan may auto-remove development data; check the retention policy')
    args = ('storage', 'usage', '--machine', host)
    previous = call(*args).get('report') or {}
    generation = previous.get('scannedAt', 0)
    deadline = clock() + SCAN_SECONDS
    response = call(*args, '--rescan')
    while clock() < deadline:
        scan, report = response['scan'], response.get('report')
        if scan['state'] == 'failed':
            raise ValueError(f"BB storage rescan failed: {scan.get('message', 'unknown error')}")
        if scan['state'] == 'idle':
            if report and report['hostId'] == host and report['scannedAt'] > generation:
                return report
            raise ValueError('BB storage rescan produced no fresh local report')
        if scan['state'] != 'scanning':
            raise ValueError('unknown BB storage scan state')
        pause(3)
        response = call(*args)
    raise ValueError('BB storage rescan did not finish within 600 seconds')


def review(report):
    developer = report['developerStorage']
    missing = [entry for entry in developer['entries'] if not entry['current']
               and entry['sourcePathState'] == 'missing'] if developer else []
    unknown = [entry['name'] for entry in developer['entries'] if not entry['current']
               and entry['sourcePathState'] == 'unknown'] if developer else []
    leftovers = report['leftoverWorktrees']
    return {
        'remove-orphans': {
            'candidate_count': report['orphanCount'], 'candidate_bytes': report['orphanBytes'],
            'limitation': 'preview exposes totals only; discard can stop processes and cannot bind reviewed paths',
        },
        'remove-dev-instances': {
            'candidate_count': len(missing), 'candidate_bytes': sum(entry['sizeBytes'] for entry in missing),
            'paths': [str(Path(developer['path'], entry['name'])) for entry in missing],
            'unknown_entries': unknown,
            'limitation': 'named cleanup only after local checkout and process checks',
        },
        'retry-worktree-cleanup': {
            'candidate_count': len(leftovers), 'candidate_bytes': report['leftoverWorktreeBytes'],
            'paths': [entry['path'] for entry in leftovers],
            'limitation': 'retry selects live retired environments, including unmeasured entries absent from usage',
        },
    }


def path_aliases(path):
    """The DevCloud /tmp bind mount can hide a deleted cwd's other spelling."""
    yield path
    tmp, backing = Path('/tmp'), Path('/data/system-tmp')
    try:
        bound = tmp.samefile(backing)
    except FileNotFoundError:
        return
    if bound and path.is_relative_to(tmp):
        yield backing / path.relative_to(tmp)
    elif bound and path.is_relative_to(backing):
        yield tmp / path.relative_to(backing)


def checkout_missing(path):
    for alias in path_aliases(path):
        try:
            alias.lstat()
        except FileNotFoundError:
            continue
        return False
    return True


def instance_in_use(instance, source, proc=Path('/proc')):
    # BB's own running bit is based on a short-lived daemon lock; also
    # inspect launcher/supervisor evidence and live process paths.
    lock = instance / 'daemon.lock.lock'
    if lock.exists() and time.time() - lock.stat().st_mtime < 15:
        return 'fresh BB daemon lock'
    pids, ports = set(), set()
    runtime = instance / 'bb-app-runtime.json'
    if runtime.exists():
        record = json.loads(runtime.read_text())
        pids.add(record['pid'])
        ports.add(urlsplit(record['serverUrl']).port)
    broker = instance / 'desktop-browser-broker.json'
    if broker.exists():
        record = json.loads(broker.read_text())
        ports.update(urlsplit(record[key]).port for key in ('serverUrl', 'url'))
    for root in (instance, instance / 'dev-supervisors'):
        for path in root.glob('*.pid'):
            pids.add(int(path.read_text().strip()))
        for path in root.glob('*.port'):
            ports.add(int(path.read_text().strip()))
    if any(type(pid) is not int or pid <= 0 for pid in pids):
        raise ValueError('invalid BB instance PID')
    if any(type(port) is not int or not 0 < port <= 65535 for port in ports):
        raise ValueError('invalid BB instance port')
    for pid in sorted(pids):
        if (proc / str(pid)).exists():
            return f'live recorded PID {pid}'
    if ports:
        port_strings = {str(port) for port in ports}
        listening = subprocess.run(['ss', '-H', '-lntu'], text=True, capture_output=True,
                                   check=True, timeout=10).stdout
        if any(line.split()[4].rsplit(':', 1)[-1] in port_strings
               for line in listening.splitlines()):
            return 'recorded BB port in use'
    paths = {os.fsencode(alias) for path in (instance, source, source.resolve())
             for alias in path_aliases(path)}
    def matches(target):
        return any(target == path or target.startswith(path + b'/') for path in paths)

    def resolves(value, cwd):
        if value.startswith(b'/') or cwd and value:
            target = value if value.startswith(b'/') else os.path.join(cwd, value)
            return matches(os.path.realpath(target))
        return False

    pattern = re.compile(rb'(?<![\w./-])(?:' + b'|'.join(map(re.escape, sorted(paths)))
                         + rb')(?=$|[/\s\x00\x22\x27,:])')
    for process in proc.iterdir():
        if not process.name.isdecimal():
            continue
        cwd = None
        for link in ('cwd', 'exe'):
            try:
                target = os.fsencode(os.readlink(process / link)).removesuffix(b' (deleted)')
            except (FileNotFoundError, ProcessLookupError):
                continue
            if link == 'cwd':
                cwd = target
            if matches(target):
                return f'PID {process.name} {link} refers to instance or checkout'
        try:
            argv = (process / 'cmdline').read_bytes()
        except (FileNotFoundError, ProcessLookupError):
            continue
        if pattern.search(argv):
            return f'PID {process.name} argv refers to instance or checkout'
        previous = b''
        for arg in argv.split(b'\0'):
            value = arg.partition(b'=')[2] if arg.startswith(b'-') and b'=' in arg else arg
            if (b'/' in value or previous == b'--data-dir' or arg.startswith(b'--data-dir=')) and resolves(value, cwd):
                return f'PID {process.name} argv resolves to instance or checkout'
            previous = arg
        # BB's launcher also supports a data directory supplied only via env.
        try:
            env = (process / 'environ').read_bytes().split(b'\0')
        except (FileNotFoundError, ProcessLookupError):
            continue
        if any(value.startswith(b'BB_DATA_DIR=') and resolves(value.split(b'=', 1)[1], cwd) for value in env):
            return f'PID {process.name} BB_DATA_DIR refers to instance or checkout'
    return None


def remove_developer_instances(call, host, developer, action, execute):
    results = []
    for entry in developer['entries'] if developer else []:
        if entry['current'] or entry['sourcePathState'] != 'missing':
            continue
        name = entry['name']
        root = Path(developer['path'])
        instance = root / name
        row = {'path': str(instance), 'result': 'deferred' if execute else 'retained'}
        results.append(row)
        try:
            if (not re.fullmatch(r'[a-zA-Z0-9._-]+', name) or name in ('.', '..')
                    or root != Path.home() / '.bb-dev' or root.resolve(strict=True) != root):
                raise ValueError('invalid local BB instance directory')
            initial = instance.lstat()
            if not stat.S_ISDIR(initial.st_mode):
                raise ValueError('BB instance is not a physical directory')
            source = Path(entry['sourcePath'])
            if not source.is_absolute() or not checkout_missing(source):
                raise ValueError('checkout is not confirmed missing')
            launch = instance / 'bb-dev-instance.json'
            if launch.exists() and Path(json.loads(launch.read_text())['repoRoot']) != source:
                raise ValueError('BB instance checkout record changed')
            if entry['running'] is not False:
                raise ValueError('BB reports instance running or unknown')
            reason = instance_in_use(instance, source)
            if reason:
                raise ValueError(reason)
            if execute:
                # The first proc walk can miss a launcher started during it.
                # A stable directory inode does not prove the instance stayed idle.
                reason = instance_in_use(instance, source)
                if reason:
                    raise ValueError(reason)
            current = instance.lstat()
            if ((initial.st_dev, initial.st_ino) != (current.st_dev, current.st_ino)
                    or not checkout_missing(source)
                    or (launch.exists() and Path(json.loads(launch.read_text())['repoRoot']) != source)):
                raise ValueError('instance or checkout changed during check')
            if execute:
                result = call('storage', 'remove-dev-instances', '--machine', host,
                              '--instance', name, '--yes')
                if (result['removedCount'] != 1 or result['stoppedProcessCount'] != 0
                        or not checkout_missing(instance)):
                    raise ValueError('BB did not confirm one removal with no process stops')
                row.update(result='removed', bytes=result['removedBytes'])
            else:
                row['result'] = 'ready'
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError, subprocess.SubprocessError) as exc:
            row['reason'] = str(exc)
    action['instances'] = results
    action['removed_count'] = sum(row['result'] == 'removed' for row in results)
    action['removed_bytes'] = sum(row.get('bytes', 0) for row in results)
    if execute and results:
        action['result'] = 'deferred' if any(row['result'] == 'deferred' for row in results) else 'removed'


def maintain(call, execute):
    host = local_host(call)
    report = fresh_report(call, host)
    actions = review(report)
    for action in actions.values():
        if not execute:
            action['result'] = 'preview'
        elif action['candidate_count']:
            action['result'] = 'deferred'
        else:
            # Do not invoke an unbound destructive method just to obtain a zero count.
            action['result'] = 'no measured candidates'
    dev = actions['remove-dev-instances']
    remove_developer_instances(call, host, report['developerStorage'], dev, execute)
    return {'mode': 'execute' if execute else 'preview', 'host': host, 'scanned_at': report['scannedAt'],
            'actions': actions, 'removed_count': dev['removed_count'], 'removed_bytes': dev['removed_bytes'],
            'external_worktree_count': len(report['externalWorktrees'])}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true', help='Evaluate the owner cleanup gates after a fresh scan.')
    args = parser.parse_args(argv)
    try:
        path = Path(__file__).with_name('git_tree_sweep_bb_cli.py')
        spec = importlib.util.spec_from_file_location('binder', path)
        binder = importlib.util.module_from_spec(spec)
        exec(compile(path.read_bytes(), str(path), 'exec'), binder.__dict__)
        command = binder.command_for(binder.resolve(server_only=True))
        result = maintain(lambda *args: bb_call(command, *args), args.execute)
        path = path.with_name('bb_upgrade_retention.py')
        spec = importlib.util.spec_from_file_location('upgrade_retention', path)
        retention = importlib.util.module_from_spec(spec)
        exec(compile(path.read_bytes(), str(path), 'exec'), retention.__dict__)
        try:
            result['upgrade_retention'] = retention.run(execute=args.execute)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            result['upgrade_retention'] = {'error': str(exc)}
        print(json.dumps(result, indent=2))
        return 0
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print(json.dumps({'error': str(exc)}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
