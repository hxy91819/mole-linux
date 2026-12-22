#!/usr/bin/env python3
"""Remove Docker leftovers that nothing is using.

Default is a dry run. ``--execute`` acts. Targets (owner policy 2026-11-04, extended 2026-11-28):
anonymous test-database volumes older than one hour, dangling images older
than 24 hours, unreferenced commit/version tags older than 24 hours outside the latest
repository build batch, and BuildKit cache (72h age prune plus 10GB cap). Since 2026-12-22 also
containers stopped for 14 days (their volumes and mounted folders stay) and any image, whatever its
tag, that was built and last used more than 14 days ago. Named volumes, rollback images and
owner-protected images stay.
Go, npm, and pnpm caches are not touched: those trees stay in use.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

GIB = 2**30
BUILD_CACHE_LIMIT_BYTES = 10_000_000_000
DOCKER_LOCK_WAIT_SECONDS = 60
DOCKER_LOCK = "/run/devcloud-docker-cleanup.lock"
RETAINED_VOLUMES_PATH = "/data/metrics/ai-storage-maintenance/local-data-modes.json"
FAILED_ACTIONS = {"measure failed", "retained volumes unreadable"}


def run(cmd, timeout=1800, check=False):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=check)


def du(path):
    try:
        result = run(["du", "-sx", "-B1", path], timeout=1800)
    except subprocess.TimeoutExpired:
        return None
    parts = result.stdout.split()
    if result.returncode != 0 or not parts:
        return None
    try:
        return int(parts[0])
    except ValueError:
        return None


def free_bytes(path="/data"):
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def byte_sum(vols):
    total = 0
    for vol in vols:
        size = vol.get("bytes")
        if not isinstance(size, int):
            return None
        total += size
    return total


def load_retained_names():
    """Names that must not be deleted. None means the file exists but is unusable."""
    path = RETAINED_VOLUMES_PATH
    if not os.path.exists(path):
        return set()
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        vols = data["retained_volumes"]
        if not isinstance(vols, list):
            raise ValueError("retained_volumes")
        names = set()
        for item in vols:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                raise ValueError("name")
            names.add(item["name"])
        return names
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None


def anonymous_db_volumes(min_age_seconds):
    """Dangling anonymous MySQL/PostgreSQL volumes, or empty ones. None if the listing failed."""
    listed = run(["docker", "volume", "ls", "-q", "-f", "dangling=true"], timeout=60)
    if listed.returncode != 0:
        return None
    ids = listed.stdout.split()
    if not ids:
        return []
    inspected = run(["docker", "volume", "inspect", *ids], timeout=120)
    if inspected.returncode != 0:
        return None
    try:
        payload = json.loads(inspected.stdout or "[]")
    except json.JSONDecodeError:
        return None
    out = []
    now = time.time()
    for vol in payload:
        name, labels, mount = vol["Name"], vol.get("Labels") or {}, vol.get("Mountpoint", "")
        if not re.fullmatch(r"[0-9a-f]{64}", name) or not set(labels) <= {"com.docker.volume.anonymous"}:
            continue  # named or compose volumes are never removed here
        if vol.get("Driver") != "local" or not mount.endswith("/_data"):
            continue
        created = time.mktime(time.strptime(vol["CreatedAt"][:19], "%Y-%m-%dT%H:%M:%S"))
        if now - created < min_age_seconds:
            continue
        try:
            entries = os.listdir(mount)
        except OSError:
            continue
        if not entries:
            kind = "empty"
        elif "auto.cnf" in entries or "ibdata1" in entries:
            kind = "mysql"
        elif "PG_VERSION" in entries:
            kind = "postgres"
        else:
            continue  # unknown content stays
        out.append({"id": name, "kind": kind, "bytes": du(mount)})
    return out


def reclaimed_amount(text):
    match = re.search(r"Total reclaimed space:\s*(\S+)", text) or re.search(r"(?m)^Total:\s*(\S+)", text)
    return match.group(1) if match else None


def reclaimed_is_zero(amount):
    return bool(amount) and re.fullmatch(r"0+(?:\.0+)?B", amount.replace(" ", "")) is not None


def hold_docker_lock(wait_seconds=0):
    """Serialize hourly, manual and watermark-triggered runs of this cleaner."""
    handle = open(DOCKER_LOCK, 'a')
    deadline = time.monotonic() + wait_seconds
    try:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return handle
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    handle.close()
                    return None
                time.sleep(min(1, remaining))
    except BaseException:
        handle.close()
        raise


def producer_command(argv):
    if not argv:
        return False
    name = os.path.basename(argv[0])
    if name == b'buildctl':
        return b'build' in argv[1:]
    if name not in (b'docker', b'docker-buildx', b'docker-compose'):
        return False
    # Global options can precede the command or plugin. Ignore their values.
    args = iter(argv[1:])
    for arg in args:
        if arg in (b'-H', b'--host', b'-c', b'--context', b'--config', b'-l', b'--log-level',
                   b'--tlscacert', b'--tlscert', b'--tlskey'):
            next(args, None)
        elif arg != b'--' and arg.startswith(b'-'):
            continue
        else:
            break
    else:
        return False
    if name == b'docker-compose' or arg == b'compose':
        # Compose has additional global flags; up and run can also build.
        return any(part in (b'build', b'push', b'up', b'run')
                   for part in (arg, *args))
    if name == b'docker-buildx' or arg == b'buildx':
        return any(part in (b'build', b'bake', b'b') for part in (arg, *args))
    if arg in (b'image', b'builder', b'buildkit'):
        arg = next(args, b'')
    return arg in (b'build', b'push')


def docker_producer(proc=Path('/proc')):
    """Report a local build/push client; never expose its arguments."""
    for entry in proc.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            argv = (entry / 'cmdline').read_bytes().rstrip(b'\0').split(b'\0')
        except (FileNotFoundError, ProcessLookupError):
            continue
        if producer_command(argv):
            return int(entry.name)
    return None


class DockerCleanupBlocked(RuntimeError):
    pass


def check_docker_activity():
    try:
        pid = docker_producer()
    except OSError as exc:
        raise DockerCleanupBlocked(f'Docker build/push activity unknown: {exc}') from exc
    if pid is not None:
        raise DockerCleanupBlocked(f'Docker build/push active (PID {pid})')


def docker_mutation(cmd, timeout):
    # Check again after discovery and after any earlier mutation. Docker itself
    # protects container references and in-use BuildKit records at the sink.
    check_docker_activity()
    return run(cmd, timeout=timeout)


def docker_caps(args, report, quiet_notes):
    if not shutil.which("docker"):
        return
    try:
        lock = hold_docker_lock(DOCKER_LOCK_WAIT_SECONDS if args.execute else 0)
    except OSError as exc:
        report.append({'target': 'docker', 'action': 'Docker cleanup lock unavailable', 'failed': True})
        quiet_notes.append(f'docker: Docker cleanup lock unavailable: {exc}; cache prune not confirmed')
        return
    if lock is None:
        report.append({"target": "docker", "action": "skipped: Docker cleanup lock busy"})
        quiet_notes.append('docker: skipped: Docker cleanup lock busy; no Docker cleanup executed; cache prune not confirmed')
        return
    try:
        check_docker_activity()
        _docker_caps_locked(args, report, quiet_notes)
    except DockerCleanupBlocked as exc:
        reason = f'cleanup blocked: {exc}; remaining Docker cleanup not executed; cache prune not confirmed'
        report.append({'target': 'docker', 'action': reason, 'failed': isinstance(exc.__cause__, OSError)})
        quiet_notes.append(f'docker: {reason}')
    finally:
        lock.close()


def docker_json(kind, names):
    """Only accept a complete, successful inspect; partial evidence never authorizes removal."""
    out = []
    for offset in range(0, len(names), 100):
        batch = names[offset:offset + 100]
        result = run(['docker', kind, 'inspect', *batch], timeout=120)
        if result.returncode:
            raise ValueError(f'{kind} inspect failed: {result.stderr.strip()}')
        payload = json.loads(result.stdout)
        if not isinstance(payload, list) or len(payload) != len(batch):
            raise ValueError(f'{kind} inspect incomplete')
        out.extend(payload)
    return out


def container_images(running=False):
    result = run(['docker', 'container', 'ls', '-q' if running else '-aq', '--no-trunc'], timeout=60)
    if result.returncode:
        raise ValueError('container listing failed: ' + result.stderr.strip())
    images = set()
    for container in docker_json('container', result.stdout.split()):
        image = container['Image']
        if not isinstance(image, str) or not image:
            raise ValueError('container image missing')
        images.add(image)
    return images


def image_created(image):
    created = datetime.fromisoformat(image['Created'].replace('Z', '+00:00'))
    if created.tzinfo is None:
        raise ValueError('image Created has no timezone')
    return created.timestamp()


IMAGE_RETENTION_SECONDS = 24 * 3600
IDLE_SECONDS = 14 * 86400
ROLLBACK_IMAGE = re.compile(r'rollback|retain|protected')
IMAGE_FIRST_SEEN = Path.home() / '.local/state/devcloud-storage-upkeep/docker-image-first-seen.json'


def observe_images(image_ids, *, persist, now=None, used=()):
    """When each installed image was last in use; until then, when it was first seen."""
    now = time.time() if now is None else now
    try:
        previous = json.loads(IMAGE_FIRST_SEEN.read_bytes())
    except FileNotFoundError:
        previous = {}
    if not isinstance(previous, dict) or any(
            type(at) not in (float, int) or not math.isfinite(at) or at < 0 for at in previous.values()):
        raise ValueError('invalid Docker image first-seen ledger')
    observed = {image_id: now if image_id in used else min(now, previous.get(image_id, now))
                for image_id in image_ids}
    if persist and observed != previous:
        IMAGE_FIRST_SEEN.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', dir=IMAGE_FIRST_SEEN.parent, delete=False) as output:
            name = Path(output.name)
            try:
                json.dump(observed, output, sort_keys=True)
                output.write('\n')
                output.close()
                name.replace(IMAGE_FIRST_SEEN)
            finally:
                name.unlink(missing_ok=True)
    return observed


def image_name(tag):
    """Normalize the Docker Hub spellings used by pull and container events."""
    tag = tag.removeprefix('docker.io/').removeprefix('index.docker.io/').removeprefix('library/')
    return tag.rsplit('@', 1)[0] if '@' in tag else tag


def registry_version_activity(tag, image, first_seen):
    # Registry-backed version tags include upstream service images. Leave
    # commit-batch turnover governed by its existing build/refs policy.
    if not image.get('RepoDigests') or not (image_batch(tag) or '').startswith('version:'):
        return None
    raw = (image.get('Metadata') or {}).get('LastTagTime')
    try:
        tagged = datetime.fromisoformat(raw.replace('Z', '+00:00')) if raw else None
        tagged_at = tagged.timestamp() if tagged and tagged.year > 1 and tagged.tzinfo is not None else None
    except (ValueError, OverflowError, OSError, AttributeError):
        tagged_at = None
    if tagged_at is None:
        if time.time() - first_seen.get(image['Id'], time.time()) < IMAGE_RETENTION_SECONDS:
            return 'registry image first seen within 24 hours'
    elif time.time() - tagged_at <= IMAGE_RETENTION_SECONDS:
        return 'registry image tagged within 24 hours'
    return recent_use(tag, image)


def recent_use(tag, image):
    # Docker does not expose last-used on image inspect. Check recent use
    # recorded by this host's journald driver, plus daemon pull/start events.
    now = int(time.time())
    since = now - IMAGE_RETENTION_SECONDS
    name = image_name(tag)
    aliases = {tag, name, 'docker.io/' + name}
    if '/' not in name:
        aliases.update(('library/' + name, 'docker.io/library/' + name, 'index.docker.io/library/' + name))
    try:
        journal = run(['journalctl', '--quiet', '--no-pager', '--since', f'@{since}', '--lines=1',
                       '--output=json', *['IMAGE_NAME=' + a for a in sorted(aliases)]], timeout=10)
        if journal.returncode:
            return 'registry image recent use unknown'
        if journal.stdout.strip():
            return 'registry image used within 24 hours'
        events = run(['docker', 'events', '--since', str(since), '--until', str(now),
                      '--filter', 'event=pull', '--filter', 'event=create',
                      '--filter', 'event=start', '--format', '{{json .}}'], timeout=10)
        if events.returncode:
            return 'registry image recent use unknown'
        for line in events.stdout.splitlines():
            event = json.loads(line)
            actor = event.get('Actor') or {}
            attrs = actor.get('Attributes') or {}
            source = attrs.get('image') or event.get('from') or actor.get('ID') or ''
            if (source == image['Id'] or source in (image.get('RepoDigests') or [])
                    or image_name(source) == name):
                return 'registry image pulled or used within 24 hours'
    except (ValueError, TypeError, AttributeError, OSError, subprocess.TimeoutExpired):
        return 'registry image recent use unknown'
    return None


def images_in_use(tags):
    """Images running now or used in the last day. Hourly runs turn this into a last-used time:
    `docker run --rm` leaves no container behind."""
    used = container_images(running=True)
    # An answer that could not be read counts as use: it only delays removal.
    used.update(image['Id'] for tag, image in tags.items()
                if image['Id'] not in used and '@' not in tag and recent_use(tag, image))
    return used


def idle(image, last_used):
    """Built, and last used on this host, more than 14 days ago."""
    return time.time() - max(image_created(image), last_used.get(image['Id'], time.time())) > IDLE_SECONDS


def owner_protected(image):
    labels = (image.get('Config') or {}).get('Labels') or {}
    return any(labels.get(key) == 'true' for key in ('mole.protect', 'devcloud.protect'))


def image_batch(tag):
    """Commit suffixes and dotted versions identify a build batch, independent of variant."""
    if '@' in tag:
        return None  # a digest left behind by a moved tag
    value = tag.rsplit(':', 1)[1]
    commit = re.search(r'(?:^|[-_])([0-9a-fA-F]{7,64})$', value)
    if commit:
        return 'commit:' + commit.group(1).lower()
    version = re.search(r'(?:^|[-_])(v?\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?)$', value)
    return 'version:' + version.group(1).removeprefix('v') if version else None


def newest_batch_tags(tags, tag):
    repo = tag.rsplit(':', 1)[0]
    batches = {}
    for name, image in tags.items():
        batch = image_batch(name)
        if name.rsplit(':', 1)[0] == repo and batch:
            batches[batch] = max(batches.get(batch, float('-inf')), image_created(image))
    if not batches:
        return []
    newest = max(batches.values())
    latest = {key for key, created in batches.items() if created == newest}
    return sorted((name for name in tags if name.rsplit(':', 1)[0] == repo and image_batch(name) in latest),
                  key=lambda name: image_created(tags[name]), reverse=True)


def tagged_inventory(image_ids=None):
    listed = run(['docker', 'image', 'ls', '-aq', '--no-trunc'], timeout=60)
    if listed.returncode:
        raise ValueError('image listing failed: ' + listed.stderr.strip())
    images = docker_json('image', list(dict.fromkeys(listed.stdout.split())))
    tags = {}
    for image in images:
        # Parse every creation time before any removal: unknown inventory stays intact.
        image_created(image)
        if image_ids is not None:
            image_ids.add(image['Id'])
        for tag in image.get('RepoTags') or []:
            if ':' in tag.rsplit('/', 1)[-1] and not tag.startswith('<none>'):
                tags[tag] = image
        if not image.get('RepoTags'):  # `image prune` skips an image that still has a digest
            tags.update((digest, image) for digest in image.get('RepoDigests') or [])
    return tags


def tagged_images(args, report, quiet_notes, *, record_seen=False):
    target = 'docker old commit/version image batches'
    try:
        image_ids = set()
        tags = tagged_inventory(image_ids)
        if not tags:
            observe_images(image_ids, persist=args.execute or record_seen)
            return
        try:
            references = container_images()
            first_seen = observe_images(image_ids, persist=args.execute or record_seen,
                                        used=images_in_use(tags))
        except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired) as exc:
            for tag, image in tags.items():
                report.append({'target': tag, 'image_id': image['Id'],
                               'action': 'keep: reference query failed', 'failed': True})
            quiet_notes.append(f'{target}: reference query failed: {exc}')
            return
        for tag, image in tags.items():
            entry = {'target': tag, 'image_id': image['Id'], 'image_size_bytes': image['Size']}
            newest = newest_batch_tags(tags, tag)
            unused = idle(image, first_seen)
            if owner_protected(image):
                reason = 'owner protection'
            elif image['Id'] in references:
                reason = 'container reference'
            elif any(map(ROLLBACK_IMAGE.search, image.get('RepoTags') or [])):
                reason = 'rollback image'
            elif unused:
                reason = None
            elif image_batch(tag) is None:
                reason = 'fixed tag'
            elif tag in newest:
                reason = 'latest batch'
            elif time.time() - image_created(image) <= IMAGE_RETENTION_SECONDS:
                reason = 'not older than 24 hours'
            else:
                reason = registry_version_activity(tag, image, first_seen)
            if reason is None and args.execute:
                # Rebind the exact tag and its strictly newer repository witness.
                try:
                    # Tags can be reassigned while a batch is being examined. Recompute
                    # the repository's latest batch before removing each old member.
                    fresh_tags = tagged_inventory()
                    newest = newest_batch_tags(fresh_tags, tag)
                    if tag not in fresh_tags or not (newest or unused):
                        raise ValueError('tag or latest batch disappeared during recheck')
                    if tag in newest and not unused:
                        entry['action'] = 'keep: latest batch'
                        report.append(entry)
                        continue
                    current, *witness = docker_json('image', [tag] if unused else [tag, newest[0]])
                except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired) as exc:
                    entry.update(action='keep: final image query failed', failed=True, error=str(exc))
                    report.append(entry)
                    quiet_notes.append(f'{tag}: final image query failed: {exc}')
                    continue
                if current['Id'] != image['Id'] or tag not in [*(current.get('RepoTags') or []),
                                                               *(current.get('RepoDigests') or [])]:
                    reason = 'tag changed'
                elif owner_protected(current):
                    reason = 'owner protection'
                elif time.time() - image_created(current) <= IMAGE_RETENTION_SECONDS:
                    reason = 'not older than 24 hours'
                elif witness and (newest[0] not in (witness[0].get('RepoTags') or [])
                                  or image_created(witness[0]) <= image_created(current)):
                    reason = 'repository newer image changed'
                else:
                    try:
                        fresh_references = container_images()
                    except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired) as exc:
                        reason = 'reference query failed'
                        entry['failed'] = True
                        quiet_notes.append(f'{tag}: {reason}: {exc}')
                    else:
                        if current['Id'] in fresh_references:
                            reason = 'container reference'
                        elif not unused:
                            reason = registry_version_activity(tag, current, first_seen)
            entry['action'] = f'keep: {reason}' if reason else 'docker image rm ' + tag
            if reason is None and args.execute:
                result = docker_mutation(['docker', 'image', 'rm', tag], timeout=600)
                entry.update(rc=result.returncode, removed=result.returncode == 0,
                             failed=result.returncode != 0, result=result.stdout.strip(), error=result.stderr.strip())
                quiet_notes.append(f'{tag}: removed={result.returncode == 0} rc={result.returncode}')
            report.append(entry)
    except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired) as exc:
        report.append({'target': target, 'action': 'measure failed', 'error': str(exc)})
        quiet_notes.append(f'{target}: measure failed: {exc}')


def stopped_containers(args, report, quiet_notes):
    """Remove containers stopped for 14 days. `rm` without -v keeps every volume."""
    listed = run(['docker', 'container', 'ls', '-aq', '--no-trunc', '--filter', 'status=exited',
                  '--filter', 'status=created', '--filter', 'status=dead'], timeout=60)
    try:
        if listed.returncode:
            raise ValueError('container listing failed: ' + listed.stderr.strip())
        for container in docker_json('container', listed.stdout.split()):
            name = container['Name'].lstrip('/')
            ended = container['State']['FinishedAt']
            if ended.startswith('0001'):
                ended = container['Created']  # never started
            if time.time() - image_created({'Created': ended}) <= IDLE_SECONDS:
                continue
            entry = {'target': 'container ' + name, 'action': 'docker container rm ' + name}
            report.append(entry)
            if owner_protected(container):
                entry['action'] = 'keep: owner protection'
            elif any(re.fullmatch('[0-9a-f]{64}', mount.get('Name') or '') for mount in container['Mounts']):
                # The hourly rule for unnamed database volumes would delete its data an hour later.
                entry['action'] = 'keep: its data is in an unnamed volume'
            elif args.execute:
                result = docker_mutation(['docker', 'container', 'rm', container['Id']], timeout=600)
                entry.update(rc=result.returncode, failed=result.returncode != 0, error=result.stderr.strip())
                quiet_notes.append(f"container {name}: removed={result.returncode == 0}, stopped since {ended[:10]}, "
                                   f"image {container['Config']['Image']}, data kept: "
                                   + (', '.join(m.get('Name') or m['Source'] for m in container['Mounts']) or 'none'))
    except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired) as exc:
        report.append({'target': 'docker stopped containers', 'action': 'measure failed', 'error': str(exc)})
        quiet_notes.append(f'docker stopped containers: measure failed: {exc}')


def verify_old_images(report, quiet_notes):
    """Use the same image policy on a new inventory after successful cleanup."""
    rows, notes = [], []
    tagged_images(argparse.Namespace(execute=False), rows, notes, record_seen=True)
    if report_failed(rows):
        report.extend(rows)
        quiet_notes.extend(notes)
        return
    remaining = [row['target'] for row in rows if row['action'].startswith('docker image rm ')]
    report.append({'target': 'docker old image verification', 'action': 'checked',
                   'remaining': remaining})
    if remaining:
        quiet_notes.append('WARNING: eligible Docker images remain after cleanup: ' + ', '.join(remaining))


def builder_cap(report, quiet_notes):
    try:
        help_result = run(['docker', 'builder', 'prune', '--help'], timeout=60)
        if help_result.returncode:
            raise ValueError('builder prune help failed')
        for flag in ('--max-used-space', '--keep-storage'):
            if flag in help_result.stdout:
                return ['docker', 'builder', 'prune', '-f', flag, str(BUILD_CACHE_LIMIT_BYTES)]
        raise ValueError('builder prune has no supported storage limit')
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        report.append({'target': 'docker BuildKit 10GB cap', 'action': 'measure failed', 'error': str(exc)})
        quiet_notes.append(f'docker BuildKit 10GB cap: {exc}')
        return None


def _docker_caps_locked(args, report, quiet_notes):
    stopped_containers(args, report, quiet_notes)
    tagged_images(args, report, quiet_notes)
    vols = anonymous_db_volumes(args.volume_min_age_minutes * 60)
    if vols is None:
        report.append({"target": "docker anonymous test-db volumes", "action": "measure failed"})
        quiet_notes.append("docker anonymous test-db volumes: measure failed")
    else:
        retained = load_retained_names()
        if retained is None:
            report.append({"target": "docker anonymous test-db volumes", "action": "retained volumes unreadable"})
            quiet_notes.append("docker anonymous test-db volumes: retained volumes unreadable")
        else:
            chosen = [vol for vol in vols if vol["id"] not in retained]
            entry: dict[str, object] = {
                "target": "docker anonymous test-db volumes",
                "count": len(chosen),
                "bytes": byte_sum(chosen),
                "action": "docker volume rm" if chosen else "none",
            }
            if args.execute and chosen:
                removed = []
                rc = 0
                for offset in range(0, len(chosen), 25):
                    batch = [vol["id"] for vol in chosen[offset:offset + 25]]
                    result = docker_mutation(["docker", "volume", "rm", *batch], timeout=600)
                    if result.returncode != 0:
                        rc = result.returncode
                    removed += result.stdout.split()  # in-use volumes are refused by Docker itself
                removed_ids = set(removed)
                removed_bytes = byte_sum([vol for vol in chosen if vol["id"] in removed_ids]) or 0
                entry.update(removed=len(removed))
                if removed or rc:
                    quiet_notes.append(
                        f"docker anonymous test-db volumes: removed {len(removed)} ({removed_bytes} bytes) rc={rc}"
                    )
            report.append(entry)
    cap = builder_cap(report, quiet_notes)
    prunes = [
        ("docker dangling images older than 24h", ["docker", "image", "prune", "-f", "--filter", "until=24h",
             "--filter", "label!=mole.protect=true", "--filter", "label!=devcloud.protect=true"]),
        ("docker BuildKit cache older than 72h", ["docker", "builder", "prune", "-f", "--filter", "until=72h"]),
    ]
    if cap:
        prunes.append(("docker BuildKit cache at most 10GB", cap))
    for target, cmd in prunes:
        entry = {"target": target, "action": " ".join(cmd)}
        if args.execute:
            result = docker_mutation(cmd, timeout=1800)
            # New buildx clients advertise this flag even with an older BuildKit daemon.
            # That version check rejects before pruning; only this exact refusal permits
            # the older keep-storage protocol, never a retry on permission/daemon errors.
            if (result.returncode != 0 and '--max-used-space' in cmd
                    and 'buildkit v0.17.0+ is required for max-used-space and min-free-space filters' in result.stderr):
                entry['unsupported_attempt'] = {'action': ' '.join(cmd), 'rc': result.returncode,
                                                'error': result.stderr.strip()}
                cmd = ['docker', 'builder', 'prune', '-f', '--keep-storage', str(BUILD_CACHE_LIMIT_BYTES)]
                entry['action'] = ' '.join(cmd)
                result = docker_mutation(cmd, timeout=1800)
            entry.update(rc=result.returncode, result=(result.stdout.strip().splitlines() or [""])[-1][:200],
                         error=result.stderr.strip())
            if result.returncode != 0:
                entry["failed"] = True
            amount = reclaimed_amount(result.stdout + "\n" + result.stderr)
            if result.returncode != 0 or not reclaimed_is_zero(amount):
                quiet_notes.append(f"{target}: reclaimed {amount or 'unknown'} rc={result.returncode}"
                                   + (f" {result.stderr.strip()}" if result.returncode else ""))
        report.append(entry)

    if args.execute and not report_failed(report):
        verify_old_images(report, quiet_notes)


def report_failed(report):
    return any(entry.get("failed") or entry.get("action") in FAILED_ACTIONS for entry in report)


def entry_line(entry):
    size = f" {entry['bytes'] / GIB:.1f} GiB" if isinstance(entry.get("bytes"), int) else ""
    where = f" ({entry['path']})" if entry.get("path") else ""
    return f"- {entry['target']}{where}{size}: {entry['action']}"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Remove unused Docker leftovers.")
    ap.add_argument("--volume-min-age-minutes", type=float, default=60)
    ap.add_argument("--execute", action="store_true", help="act; default is a dry run")
    ap.add_argument("--quiet", action="store_true",
                    help="print only reclaim, failures, or blocked/unchecked maintenance")
    args = ap.parse_args(argv)

    before = free_bytes()
    report = []
    quiet_notes = []
    docker_caps(args, report, quiet_notes)
    after = free_bytes()
    if args.quiet:
        if quiet_notes:
            print("\n".join(quiet_notes))
        return 1 if report_failed(report) else 0
    print(json.dumps({"execute": args.execute, "free_before": before, "free_after": after,
                      "items": report}, ensure_ascii=False, indent=1))
    for entry in report:
        print(entry_line(entry), file=sys.stderr)
    return 1 if report_failed(report) else 0


if __name__ == "__main__":
    sys.exit(main())
