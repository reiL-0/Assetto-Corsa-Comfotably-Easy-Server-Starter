"""The pace-car monitor (app/live/pacelog.py): one line every 2 s with the speed and the peak sideways g."""
import json
import math

from app.live.pacelog import MAX_BYTES, PaceLog


def _drive(log, radius_m, kmh, seconds, hz=5):
    """A car on a circle of `radius_m` at `kmh`: the velocity vector turns at v/r rad/s."""
    v, w, out = kmh / 3.6, kmh / 3.6 / radius_m, []
    for k in range(int(seconds * hz) + 1):
        t = k / hz
        line = log.tick(100.0 + t, kmh, (v * math.sin(w * t), v * math.cos(w * t)))
        if line:
            out.append(line)
    return out


def test_it_reads_the_sideways_g_of_a_corner(tmp_path):
    out = _drive(PaceLog(tmp_path / "p.jsonl"), radius_m=50, kmh=90, seconds=5)   # v = 25 m/s, 50 m: a = v^2/r = 12.5 m/s2 = 1.27 g
    assert out and all(abs(x["lat_g"] - 1.27) < 0.1 and x["kmh"] == 90 and x["cmd"] == 90 for x in out), out
    assert len((tmp_path / "p.jsonl").read_text().splitlines()) == len(out)


def test_a_straight_is_zero_g_and_one_line_every_two_seconds(tmp_path):
    out = _drive(PaceLog(tmp_path / "p.jsonl"), radius_m=1e9, kmh=120, seconds=7)
    assert [x["lat_g"] for x in out] == [0.0] * len(out) and len(out) == 3


def test_the_file_never_grows_without_a_limit(tmp_path):
    p = tmp_path / "p.jsonl"
    p.write_text("x" * (MAX_BYTES + 1))
    PaceLog(p).tick(0.0, 80, (20.0, 0.0)), PaceLog(p).tick(5.0, 80, (20.0, 0.0))
    log = PaceLog(p)
    log.tick(0.0, 80, (20.0, 0.0))
    assert log.tick(2.5, 80, (20.0, 0.0)) and (tmp_path / "p.jsonl.1").exists() and p.stat().st_size < 200


def test_a_unwritable_place_does_not_break_the_tick(tmp_path):
    f = tmp_path / "a_file"
    f.write_text("")
    log = PaceLog(f / "p.jsonl")   # a file where a folder is needed
    log.tick(0.0, 80, (20.0, 0.0))
    assert log.tick(3.0, 80, (20.0, 0.0)) is None


def test_the_monitor_of_the_manager_logs_only_while_the_pace_car_leads(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from app import racecontrol as adapter
    from app.config import settings
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(adapter, "_pace_logs", {})
    inst = SimpleNamespace(server_id=5, acsp=SimpleNamespace(cars={9: {"velocity": [20.0, 0.0, 0.0]}}))
    rc = SimpleNamespace(pace_car=9, pace_out=True, pace_live=None, pace_car_kmh=100, flag="yellow")
    adapter._pace_monitor(inst, rc, 0.0)
    adapter._pace_monitor(inst, rc, 2.5)
    f = tmp_path / "instances" / "5" / "pace_log.jsonl"
    assert json.loads(f.read_text())["kmh"] == 72
    rc.pace_out = False   # it is in the pits: no line
    adapter._pace_monitor(inst, rc, 9.0)
    adapter._pace_monitor(inst, rc, 12.0)
    assert len(f.read_text().splitlines()) == 1
