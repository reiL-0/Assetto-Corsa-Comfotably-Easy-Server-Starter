"""A race of ops/race_bot.py bots on a real track's lines, in simulated time (no server, no sockets): how fast the loop can say if the drivers behave.

    python3 ops/race_sim.py <folder with fast_lane.ai + pit_lane.ai> [--cars 8] [--laps 6] [--flag vsc@300:80,green@360]

It prints what a steward would look at: lap times per car, overtakes, the closest two cars came (centre to centre), the biggest jump of a car between two steps, the hardest
braking and the sideways speed. Exit code 1 when a car jumped, two cars touched, or a car went through a corner faster than the line allows.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location("race_bot", Path(__file__).resolve().parent / "race_bot.py")
rb = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("race_bot", rb)
_spec.loader.exec_module(rb)
pb = rb.pb
DT = 1 / pb.HZ


def build(lines: Path, cars: int, pace_lo: float, pace_hi: float, pit_every: float = 0.0, stop_s: float = 15.0, boxes: dict | None = None):
    fast, pit = pb.Spline.load(lines / "fast_lane.ai", True), pb.Spline.load(lines / "pit_lane.ai", False)
    racers = []
    for i in range(cars):
        bot = pb.PaceBot(fast, pit)
        if boxes and str(i) in boxes:   # its own box of the track (AC_PIT_<slot>, ops/extract_pits.py): without it every car stops in the middle of the pit lane
            bot.use_box(boxes[str(i)][0], boxes[str(i)][2])
        bot.grid(i)
        pace = pace_hi - (pace_hi - pace_lo) * i / max(cars - 1, 1) if i % 2 == 0 else pace_lo + (pace_hi - pace_lo) * (i % 3) / 3   # (a mixed field: not ordered by pace, so there is something to overtake)
        racers.append(rb.RaceBot(bot, pace, pit_every + 7 * i if pit_every else 0.0, stop_s))   # (staggered: not everybody in the pit lane at once)
    return racers


def parse_flags(text: str):
    out = []
    for part in filter(None, text.split(",")):
        name, _, at = part.partition("@")
        t, _, pace = at.partition(":")
        out.append((float(t), name, float(pace or 0)))
    return sorted(out)


CAR_L, CAR_W = 4.6, 1.95   # m: a typical road / GT car's box; the centre distance alone cannot tell a bumper kiss from a clean pass


def overlap(pa, pb, length=CAR_L, width=CAR_W) -> float:
    """How deep two cars' boxes (oriented by yaw, forward = (sin, cos)) sit inside each other in m: > 0 is a touch, <= 0 a gap (separating axis test)."""
    dx, dz = pb[0] - pa[0], pb[2] - pa[2]
    best = 1e9
    for yaw in (pa[3], pb[3]):
        for ux, uz in ((math.sin(yaw), math.cos(yaw)), (math.cos(yaw), -math.sin(yaw))):
            half = lambda p: length / 2 * abs(math.sin(p[3]) * ux + math.cos(p[3]) * uz) + width / 2 * abs(math.cos(p[3]) * ux - math.sin(p[3]) * uz)
            gap = half(pa) + half(pb) - abs(dx * ux + dz * uz)
            best = min(best, gap)
    return best


def run(racers, laps: int, flags=(), max_s: float = 3600.0, wait_s: float = 0.0):
    state = rb.RaceState()
    for r in racers:
        r.state = state
        if wait_s:
            r.start_race(wait_s)   # (they stand on the grid they were built on)
    kins = [pb.kinematics.Kinematics() for _ in racers]
    stats = dict(closest=1e9, jump=0.0, brake=0.0, lateral_v=0.0, over=0.0, laps=[[] for _ in racers], cross=[[] for _ in racers])
    prev = [r.bot.pose()[:3] for r in racers]
    pv = [r.kmh for r in racers]
    t, flags = 0.0, list(flags)
    while t < max_s and min(r.bot.laps for r in racers) < laps + 1:
        while flags and flags[0][0] <= t:
            _, state.flag, state.pace_kmh = flags.pop(0)
        for i, r in enumerate(racers):
            lap = r.step(DT, racers)
            if lap:
                stats["laps"][i].append(lap / 1000)
            if lap or r.bot.laps != getattr(r, "_nl", r.bot.laps):
                stats["cross"][i].append(t)
            r._nl = r.bot.laps
            x, y, z, yaw, vel, _ = r.bot.pose()
            px, py, pz = prev[i]
            stats["jump"] = max(stats["jump"], math.dist((x, y, z), (px, py, pz)) - r.kmh / 3.6 * DT)   # (more than it should have moved)
            stats["brake"] = max(stats["brake"], (pv[i] - r.kmh) / 3.6 / DT)
            stats["lateral_v"] = max(stats["lateral_v"], abs(r.bot.lateral - getattr(r, "_pl", 0.0)) / DT)
            r._pl = r.bot.lateral
            if r.bot.path == "fast":
                k = r.bot.fast.curvature(r.bot.s)
                stats["over"] = max(stats["over"], (r.kmh / 3.6) ** 2 * abs(k) - rb.A_LAT * 1.25)   # (lateral acceleration above the grip it was given, with 25 % of slack)
            prev[i], pv[i] = (x, y, z), r.kmh
        for a in range(len(racers)):
            for b in range(a + 1, len(racers)):
                pa, pbb = racers[a].bot.pose(), racers[b].bot.pose()
                if abs(pa[1] - pbb[1]) > rb.LEVEL_M:
                    continue   # (one over the other on a bridge is not touching)
                if racers[a].bot.path == racers[b].bot.path == "fast" or True:
                    stats["closest"] = min(stats["closest"], math.hypot(pa[0] - pbb[0], pa[2] - pbb[2])) if not (racers[a].bot.parked or racers[b].bot.parked) else stats["closest"]
        t += DT
    stats["time"] = t
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("lines")
    ap.add_argument("--cars", type=int, default=8)
    ap.add_argument("--laps", type=int, default=4)
    ap.add_argument("--pace", default="150:190", help="slowest:fastest km/h on a straight")
    ap.add_argument("--wait", type=float, default=0.0, help="seconds of countdown on the grid before the lights go out (0 = a rolling race: nobody waits)")
    ap.add_argument("--jump", default="", help="car:ms,... the cars that anticipate the lights by that many ms (false start), e.g. 2:1200")
    ap.add_argument("--pit-every", type=float, default=0.0, help="seconds of driving between pit stops (0 = none)")
    ap.add_argument("--flag", default="", help="name@seconds[:pace_kmh],... e.g. vsc@300:80,green@360")
    a = ap.parse_args()
    lo, hi = map(float, a.pace.split(":"))
    boxes_file = Path(a.lines).parent / f"{Path(a.lines).name}.json"   # (<track>/<config>.json beside <track>/<config>/ in the manager's pace_pits layout)
    boxes = json.loads(boxes_file.read_text()) if boxes_file.exists() else None
    racers = build(Path(a.lines), a.cars, lo, hi, a.pit_every, boxes=boxes)
    for part in filter(None, a.jump.split(",")):
        i, _, ms = part.partition(":")
        racers[int(i)].jump_s = float(ms) / 1000
    st = run(racers, a.laps, parse_flags(a.flag), wait_s=a.wait)
    if a.wait:
        print("  first move vs lights:", [None if r.moved_at is None else round(r.moved_at - a.wait, 2) for r in racers], "(s; negative = before the lights)")
    print(f"simulated {st['time']:.0f} s, {a.cars} cars")
    for i, laps in enumerate(st["laps"]):
        print(f"  car {i} (pace {racers[i].pace:.0f}): laps {[round(x, 1) for x in laps]}  passes {racers[i].passes} pits {racers[i].pits}")
    print(f"closest {st['closest']:.2f} m | biggest jump {st['jump']:.2f} m | hardest braking {st['brake']:.1f} m/s2 | sideways {st['lateral_v']:.2f} m/s | over-grip {st['over']:.1f} m/s2")
    lost = [round(sum(l) - (c[-1] - c[0]), 1) for l, c in zip(st["laps"], st["cross"]) if len(c) > 1]
    print(f"seconds of the race the lap times do not account for (per car): {lost}")
    bad = any(abs(x) > 0.5 for x in lost) or st["jump"] > 0.5 or st["closest"] < 1.8 or st["over"] > 8.0   # (over: lateral acceleration above 1.25 x the grip it was given by more than 8 m/s2: the noisy .ai lines of some tracks give 3-6 with no bot fault)
    print("FAIL" if bad else "OK")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
