import json
import subprocess
import sys
from pathlib import Path


def test_calibration_report(tmp_path):
    row = {'driver_key': 'a', 'event': 'lap', 'data': {'ratio': 1.01}}
    (tmp_path / '2026-01-01.jsonl').write_text(json.dumps(row) + '\n')
    script = Path(__file__).resolve().parents[1] / 'ops/anticheat_calibrate.py'
    result = subprocess.check_output([sys.executable, str(script), str(tmp_path)], text=True)
    assert 'pilotos=1, vueltas=1' in result and 'propuesta=0.015' in result
