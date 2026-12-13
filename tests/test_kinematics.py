"""ops/kinematics.py: the packet fields of a believable car (wheels, gears, steer) stay coherent."""
import importlib.util
import math
from pathlib import Path

_spec = importlib.util.spec_from_file_location("kinematics", Path(__file__).resolve().parents[1] / "ops" / "kinematics.py")
k = importlib.util.module_from_spec(_spec)
import sys
sys.modules["kinematics"] = k   # (dataclass(slots=True) looks its module up)
_spec.loader.exec_module(k)
DT = 1 / 18


def test_wheel_byte_round_trip():
    for b in range(256):
        assert abs(k.wheel_byte(k.wheel_omega(b)) - b) <= 1
    assert k.wheel_byte(0.0) == 100   # still = 100 (a 0 would be a wheel spinning backwards at 100 000 rad/s)


def test_outer_wheels_faster_in_a_corner():
    f = k.Kinematics().step(DT, 20.0, 0.0, 0.1)   # left turn: right wheels outside
    assert f.wheel_bytes[1] > f.wheel_bytes[0] and f.wheel_bytes[3] > f.wheel_bytes[2]
    assert f.steer_byte > 127 and f.roll < 0 or f.roll == 0   # steers one way, leans the other


def test_straight_at_100kmh_is_in_range():
    kin = k.Kinematics()
    for _ in range(18):
        f = kin.step(DT, 100 / 3.6, 0.0, 0.0)
    assert 2 <= f.gear <= 7 and kin.cfg.rpm_idle <= f.rpm <= kin.cfg.rpm_max


def test_accelerate_and_brake_run_is_sane():
    kin, v, shifts, prev = k.Kinematics(), 0.0, [], 1
    for i in range(360):
        t = i * DT
        a = 5.0 if t < 10 else (0.0 if t < 12 else (-7.0 if v > 0 else 0.0))
        v = max(0.0, v + a * DT)
        a = 0.0 if v == 0.0 else a
        f = kin.step(DT, v, a, 0.01 * math.sin(0.5 * t) if v > 5 else 0.0, 0.02 * math.sin(0.3 * t))
        assert all(math.isfinite(x) for x in (f.yaw_rate, f.pitch, f.roll))
        assert all(0 <= x <= 255 for x in (*f.wheel_bytes, f.steer_byte, f.front_wheel_byte, f.gas))
        if f.gear != prev:
            shifts.append(t)
            prev = f.gear
    assert len(shifts) >= 6   # it climbs and comes back down through the gears
    assert all(b - a > 0.5 for a, b in zip(shifts, shifts[1:]))   # without hunting between two gears
