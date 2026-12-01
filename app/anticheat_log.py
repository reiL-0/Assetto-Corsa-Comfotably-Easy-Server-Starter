"""Best-effort calibration records, drained by the existing ACSP sweep."""
import hashlib
import hmac
import json
import logging
import os
import queue
import secrets
import shutil
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.config import settings

logger = logging.getLogger(__name__)
_pending = queue.Queue(maxsize=10000)
_lock = threading.Lock()
_warned = None
_day = None


def _warn(day):
    global _warned
    if _warned != day:
        _warned = day
        logger.warning('Anti-cheat calibration records dropped or unavailable')


def log(server_id, event, driver_key, data: dict, real_guid=None):
    """Queue a record without waiting for disk; driver_key is the GUID to pseudonymize."""
    try:
        if event not in {'lap', 'gear', 'setup', 'alert', 'snap'}:
            return
        _pending.put_nowait((datetime.now(timezone.utc), server_id, event, str(driver_key), dict(data), real_guid))
    except Exception:
        _warn(datetime.now(timezone.utc).date())


def flush():
    """Drain off the event loop; only one process-local writer runs at a time."""
    global _day
    if not _lock.acquire(blocking=False):
        return
    try:
        while True:
            try:
                stamp, server, event, guid, data, real = _pending.get_nowait()
            except queue.Empty:
                break
            try:
                folder = Path(settings.data_dir) / 'anticheat'
                folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.chmod(folder, 0o700)
                salt_file = folder / 'salt'
                try:
                    fd = os.open(salt_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError:
                    pass
                else:
                    with os.fdopen(fd, 'w') as f:
                        f.write(secrets.token_hex(16))
                os.chmod(salt_file, 0o600)
                salt = salt_file.read_bytes()
                day = stamp.date()
                if _day != day:
                    for p in folder.glob('????-??-??.jsonl'):
                        try:
                            if datetime.strptime(p.stem, '%Y-%m-%d').date() < day - timedelta(days=30):
                                p.unlink()
                        except ValueError:
                            continue
                    _day = day
                row = {'ts_utc': stamp.isoformat(), 'server_id': server, 'event': event,
                       'driver_key': hmac.new(salt, guid.encode(), hashlib.sha256).hexdigest()[:16], 'data': data}
                for key in ('car', 'track'):
                    if key in data:
                        row[key] = data.pop(key)
                if event == 'alert' and real:
                    row['real_guid'] = real
                line = (json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n').encode()
                path = folder / (day.isoformat() + '.jsonl')
                total = sum(p.stat().st_size for p in folder.iterdir() if p.is_file())
                if shutil.disk_usage(folder).free < 1024**3 or (path.stat().st_size if path.exists() else 0) + len(line) > 50*1024**2 or total + len(line) > 500*1024**2:
                    _warn(day)
                    continue
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, 'ab') as f:
                    os.fchmod(f.fileno(), 0o600)
                    f.write(line)
            except Exception:
                _warn(stamp.date())
    finally:
        _lock.release()
