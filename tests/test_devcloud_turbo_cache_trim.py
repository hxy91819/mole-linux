import importlib.util
import os
from pathlib import Path
import time

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / '.claude/skills/devcloud-storage-upkeep/scripts/turbo_cache_trim.py'
spec = importlib.util.spec_from_file_location('turbo_cache_trim', SCRIPT)
trim = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trim)


def entry(root, key='0123456789abcdef'):
    paths = [root / (key + suffix) for suffix in ('.tar.zst', '-manifest.json', '-meta.json')]
    old = time.time() - 31 * 86400
    for path in paths:
        path.write_bytes(b'fixture')
        os.utime(path, (old, old))
    return paths


@pytest.fixture
def idle(monkeypatch):
    monkeypatch.setattr(trim, 'turbo_running', lambda: False)


def test_preview_then_delete_one_complete_group(tmp_path, idle):
    old = entry(tmp_path)
    unrelated = entry(tmp_path, 'not-a-turbo-hash')
    assert trim.trim(tmp_path, False)['groups'] == 1
    assert all(p.exists() for p in old)
    assert trim.trim(tmp_path, True)['groups'] == 1
    assert set(tmp_path.iterdir()) == set(unrelated)


@pytest.mark.parametrize('change', ['access', 'write', 'missing', 'symlink', 'hardlink', 'directory'])
def test_one_protected_member_keeps_whole_group(tmp_path, change, idle):
    archive, manifest, meta = entry(tmp_path)
    recent = time.time() - 29 * 86400
    if change == 'access':
        os.utime(archive, (recent, archive.stat().st_mtime))
    elif change == 'write':
        os.utime(manifest, (manifest.stat().st_atime, recent))
    elif change == 'hardlink':
        os.link(meta, tmp_path / 'other')
    else:
        meta.unlink()
        if change == 'symlink':
            meta.symlink_to(archive)
        elif change == 'directory':
            meta.mkdir()
    before = set(tmp_path.iterdir())
    assert trim.trim(tmp_path, True)['groups'] == 0
    assert set(tmp_path.iterdir()) == before


@pytest.mark.parametrize('event', ['busy', 'start', 'hit', 'unknown'])
def test_recheck_at_deletion(tmp_path, monkeypatch, event):
    paths = entry(tmp_path)
    def probe():
        if probe.initial:
            probe.initial = False
            return event == 'busy'
        if event == 'unknown':
            raise PermissionError
        if event == 'hit':
            os.utime(paths[-1])
        return event == 'start'
    probe.initial = True
    monkeypatch.setattr(trim, 'turbo_running', probe)
    if event == 'unknown':
        with pytest.raises(PermissionError):
            trim.trim(tmp_path, True)
    else:
        assert trim.trim(tmp_path, True)['groups'] == 0
    assert set(tmp_path.iterdir()) == set(paths)


def test_redirected_root(tmp_path):
    alias = tmp_path / 'alias'
    alias.symlink_to(tmp_path)
    with pytest.raises(ValueError):
        trim.trim(alias, True)


@pytest.mark.parametrize('comm,argv', [(b'turbo', b'turbo\0run'), (b'node', b'node\0/bin/turbo\0run')])
def test_active_process(tmp_path, comm, argv):
    pid = tmp_path / '123'
    pid.mkdir()
    (pid / 'comm').write_bytes(comm)
    (pid / 'cmdline').write_bytes(argv)
    assert trim.turbo_running(tmp_path)
