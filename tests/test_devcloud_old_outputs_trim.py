"""Old output and DSH versions: what nobody changed for 30 days or uses goes; the previous DSH stays."""
import importlib.util
from pathlib import Path
import os
import time

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / '.claude/skills/devcloud-storage-upkeep/scripts/old_outputs_trim.py'
spec = importlib.util.spec_from_file_location('old_outputs_trim', SCRIPT)
trim = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trim)


@pytest.fixture
def host(tmp_path, monkeypatch):
    for name in ('output', 'dsh', 'jobs', 'proc'):
        (tmp_path / name).mkdir()
    for name in ('0.3.0-rc.1-20261214.1', '0.3.0-rc.2-20261215.1', '0.3.0-rc.4-20261221.1', '0.3.0-rc.5-20261221.2'):
        (tmp_path / 'dsh' / name).mkdir()
    (tmp_path / 'bin').symlink_to(tmp_path / 'dsh/0.3.0-rc.4-20261221.1')
    monkeypatch.setattr(trim, 'OUTPUT', tmp_path / 'output')
    monkeypatch.setattr(trim, 'DSH', tmp_path / 'dsh')
    monkeypatch.setattr(trim, 'DSH_COMMAND', tmp_path / 'bin')
    monkeypatch.setattr(trim, 'JOBS', [tmp_path / 'jobs'])
    monkeypatch.setattr(trim, 'PROC', tmp_path / 'proc')
    # A file's ctime cannot be set back, so time moves instead.
    monkeypatch.setattr(trim.time, 'time', lambda now=time.time(): now + 31 * 86400)
    real = trim.subprocess.check_output
    monkeypatch.setattr(trim.subprocess, 'check_output', lambda cmd, **kw: '' if cmd[0] == 'docker' else real(cmd, **kw))
    return tmp_path


def left(folder):
    return sorted(p.name for p in folder.iterdir())


def test_output_nobody_changed_or_uses_goes(host):
    output = host / 'output'
    for name in ('old', 'changed', 'service', 'process', 'repo', 'service-2'):
        (output / name).mkdir()
        (output / name / 'result.log').write_text('x')
    (output / 'repo/clone/.git').mkdir(parents=True)
    later = trim.time.time() - 86400
    os.utime(output / 'changed/result.log', (later, later))
    (host / 'jobs/a.service').write_text(f'ExecStart={output}/service/run\n')
    task = host / 'proc/42'
    (task / 'fd').mkdir(parents=True)
    (task / 'cwd').symlink_to(output / 'process')
    for name in ('exe', 'root'):
        (task / name).symlink_to('/')
    for name in ('cmdline', 'maps'):
        (task / name).touch()
    before = left(output)
    assert trim.main([]) == 0
    assert left(output) == before
    assert trim.main(['--execute']) == 0
    assert left(output) == ['changed', 'process', 'repo', 'service']


def test_dsh_keeps_the_current_the_previous_and_a_newer_version(host):
    assert trim.main(['--execute']) == 0
    assert left(host / 'dsh') == ['0.3.0-rc.2-20261215.1', '0.3.0-rc.4-20261221.1', '0.3.0-rc.5-20261221.2']
