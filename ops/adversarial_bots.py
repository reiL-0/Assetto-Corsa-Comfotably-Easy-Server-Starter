"""Adversarial drills for the race bots on a REAL track's lines (what the toy circle of the tests cannot show).

    python3 ops/adversarial_bots.py <folder with fast_lane.ai + pit_lane.ai>

Drills (8 bots, rolling start): a near-stopped car on the line, a crawler, a yellow / VSC with an obstacle, a leader who brakes twice as hard as the others expect, and a
pit queue. Exit code 1 when two cars came closer than CLOSEST_MIN (centre to centre, cars on another level excluded) or a pit queue stalled. Found on 2026-12-13: bots braked
for cars on a bridge, the whole field waited behind a stopped car under a yellow, a hard-braking leader was rear-ended, a bot cut in front of a car coming up fast.
"""
from __future__ import annotations

import importlib.util
import math
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location("race_sim", Path(__file__).resolve().parent / "race_sim.py")
rs = importlib.util.module_from_spec(_spec)
sys.modules["race_sim"] = rs
_spec.loader.exec_module(rs)
rb = rs.rb
CLOSEST_MIN, STALL_MAX_S = 1.8, 5.0


def boxes_along(lines: Path, cars: int, spacing: float = 7.0, side: float = 3.5) -> dict:
    """Each car its own box, `spacing` m apart and `side` m left of the pit lane's line (the track's real AC_PIT dummies are not extracted for this layout): with no boxes every bot stops in the SAME place."""
    pit = rs.pb.Spline.load(lines / "pit_lane.ai", False)
    out = {}
    for i in range(cars):
        x, y, z, yaw = pit.at(pit.total * 0.35 + spacing * i)
        out[str(i)] = [x - side * math.cos(yaw), y, z + side * math.sin(yaw)]
    return out


def drill(lines: Path, cars: int, seconds: float, setup=None, flags="", pit_every=0.0, stop_s=10.0):
    racers = rs.build(lines, cars, 150.0, 190.0, pit_every=pit_every, stop_s=stop_s, boxes=boxes_along(lines, cars) if pit_every else None)
    state = rb.RaceState()
    for r in racers:
        r.state = state
    todo = sorted(setup(racers) if setup else [])
    flags = rs.parse_flags(flags)
    closest, stall, longest, t, deep, where = 9e9, [0.0] * cars, 0.0, 0.0, -9e9, None
    while t < seconds:
        while flags and flags[0][0] <= t:
            _, state.flag, state.pace_kmh = flags.pop(0)
        while todo and todo[0][0] <= t:
            todo.pop(0)[1]()
        for r in racers:
            r.step(rs.DT, racers)
        for i, r in enumerate(racers):
            stall[i] = stall[i] + rs.DT if r.bot.in_pit and not r.bot.parked and r.kmh < 3 else 0.0
            longest = max(longest, stall[i])
        for a in range(cars):
            for b in range(a + 1, cars):
                pa, pb = racers[a].bot.pose(), racers[b].bot.pose()
                if abs(pa[1] - pb[1]) <= rb.LEVEL_M and not (racers[a].bot.parked or racers[b].bot.parked):
                    closest = min(closest, math.hypot(pa[0] - pb[0], pa[2] - pb[2]))
                    o = rs.overlap(pa, pb)
                    if o > deep:
                        deep, where = o, (round(t, 1), a, b, round(math.hypot(pa[0] - pb[0], pa[2] - pb[2]), 2), round(racers[a].kmh), round(racers[b].kmh), racers[a].bot.in_pit, racers[b].bot.in_pit)
        t += rs.DT
    return round(closest, 2), round(longest, 1), round(deep, 2), where


def slow_last(kmh):
    def setup(racers):
        racers[-1].pace, racers[-1].limit = kmh, rb.speed_profile(racers[-1].bot.fast, kmh)
        return []
    return setup


def brake_check(k, at):
    def setup(racers):
        def hit():
            racers[0].brake_k, racers[0].pace = k, 15.0
            racers[0].limit = rb.speed_profile(racers[0].bot.fast, 15.0)
        return [(at, hit)]
    return setup


def main() -> int:
    lines = Path(sys.argv[1])
    drills = [
        ("near-stopped car on the line", dict(setup=slow_last(3.0), seconds=300)),
        ("crawler 10 km/h", dict(setup=slow_last(10.0), seconds=300)),
        ("stopped car + yellow", dict(setup=slow_last(3.0), flags="yellow@60:0,green@200", seconds=300)),
        ("stopped car + VSC", dict(setup=slow_last(3.0), flags="vsc@60:80,green@200", seconds=300)),
        ("leader brakes 2x at 40 s", dict(setup=brake_check(2.0, 40.0), seconds=120)),
        ("leader brakes 2x at 110 s", dict(setup=brake_check(2.0, 110.0), seconds=180)),
        ("6 bots pit together", dict(cars=6, pit_every=40.0, stop_s=10.0, seconds=600)),
    ]
    bad = 0
    for name, kw in drills:
        closest, stall, deep, where = drill(lines, kw.pop("cars", 8), **kw)
        ok = closest >= CLOSEST_MIN and stall <= STALL_MAX_S and deep <= 0.0
        bad += not ok
        print(f"{'ok ' if ok else 'BAD'} {name:32s} closest={closest:5.2f} m  longest pit stall={stall:4.1f} s  deepest box overlap={deep:5.2f} m" + (f"  at (t, a, b, centre m, km/h a, km/h b, pit a, pit b)={where}" if not ok and where else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
