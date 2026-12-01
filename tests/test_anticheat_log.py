import json
import os

from app import anticheat_log as log


def test_record_is_private_and_pseudonymous(tmp_path, monkeypatch):
    monkeypatch.setattr(log.settings, 'data_dir', str(tmp_path))
    monkeypatch.setattr(log, '_day', None)
    while not log._pending.empty():
        log._pending.get_nowait()
    log.log(7, 'lap', '123456', {'ratio': 1.0})
    log.flush()
    folder = tmp_path / 'anticheat'
    path = next(folder.glob('*.jsonl'))
    row = json.loads(path.read_text())
    assert row['driver_key'] != '123456' and len(row['driver_key']) == 16
    assert 'real_guid' not in row
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert os.stat(folder).st_mode & 0o777 == 0o700
