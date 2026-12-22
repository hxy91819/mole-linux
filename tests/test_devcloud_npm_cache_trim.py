"""npm cache trim: downloads nobody used for 14 days go together with the index files that name them."""
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import time

SCRIPT = Path(__file__).resolve().parents[1] / '.claude/skills/devcloud-storage-upkeep/scripts/npm_cache_trim.py'
spec = importlib.util.spec_from_file_location('npm_cache_trim', SCRIPT)
trim = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trim)


def entry(cache, name, atime_days, mtime_days):
    data = name.encode()
    digest = hashlib.sha512(data)
    hexed = digest.hexdigest()
    content = cache / 'content-v2/sha512' / hexed[:2] / hexed[2:4] / hexed[4:]
    content.parent.mkdir(parents=True)
    content.write_bytes(data)
    now = time.time()
    os.utime(content, (now - atime_days * 86400, now - mtime_days * 86400))
    index = cache / 'index-v5' / hexed[:2] / name
    index.parent.mkdir(parents=True, exist_ok=True)
    integrity = 'sha512-' + base64.b64encode(digest.digest()).decode()
    index.write_text('\nabc\t' + json.dumps({'key': name, 'integrity': integrity}))
    return content, index


def test_only_downloads_unused_for_14_days_go_with_their_index(tmp_path):
    old = entry(tmp_path, 'old', 20, 40)
    used = entry(tmp_path, 'downloaded-long-ago-used-lately', 2, 40)
    new = entry(tmp_path, 'new', 20, 1)
    assert trim.main(['--cache', str(tmp_path)]) == 0
    assert all(p.exists() for p in (*old, *used, *new))
    assert trim.main(['--cache', str(tmp_path), '--execute']) == 0
    assert not any(p.exists() for p in old)
    assert all(p.exists() for p in (*used, *new))


def test_an_index_file_whose_download_is_already_gone_goes_too(tmp_path):
    content, index = entry(tmp_path, 'orphan', 1, 1)
    content.unlink()
    deleted = tmp_path / 'index-v5' / 'deleted'
    deleted.write_text('\nabc\t' + json.dumps({'key': 'x', 'integrity': None}) + '\nnot json\n')
    assert trim.main(['--cache', str(tmp_path), '--execute']) == 0
    assert not index.exists() and deleted.exists()
