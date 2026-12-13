"""Runs ops/race_sim.py on EVERY track layout whose lines the managers keep (<root>/pace_lines/<track>/<layout or ->/ and the boxes of <root>/pace_pits/<track>/<layout>.json).
One line per layout; exit code 1 when any layout failed. The question it answers: do the bots drive 99 % of the installed tracks, and which are the 1 % to fix?

    python3 ops/race_sim_all.py /path/to/opr/data /path/to/grid/data [--cars 8 --laps 2 --pit-every 60]
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

_spec = importlib.util.spec_from_file_location("race_sim", Path(__file__).resolve().parent / "race_sim.py")
rs = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("race_sim", rs)
_spec.loader.exec_module(rs)


def one(job):
    root, track, layout, cars, laps, pit_every = job
    lines = Path(root) / "pace_lines" / track / layout
    name = f"{Path(root).name}/{track}/{layout}"
    try:
        pit_file = Path(root) / "pace_pits" / track / f"{layout}.json"
        boxes = json.loads(pit_file.read_text()) if pit_file.exists() else None
        racers = rs.build(lines, cars, 140.0, 190.0, pit_every, boxes=boxes)
        b = racers[0].bot
        info = f"len {b.fast.total:.0f} m, pit {b.pit.total:.0f} m, boxes {'yes' if boxes else 'NO'}, line {'yes' if b.pit_line is not None else 'NO'}"
        st = rs.run(racers, laps, max_s=2400.0)
        lost = [sum(l) - (c[-1] - c[0]) for l, c in zip(st["laps"], st["cross"]) if len(c) > 1]
        done = min(r.bot.laps for r in racers) >= laps + 1
        problems = []
        if not done: problems.append(f"did not finish ({st['time']:.0f} s)")
        if st["jump"] > 0.5: problems.append(f"jump {st['jump']:.2f} m")
        if st["closest"] < 1.8 and boxes is not None: problems.append(f"closest {st['closest']:.2f} m")
        if st["over"] > 8.0: problems.append(f"over-grip {st['over']:.1f}")
        if any(abs(x) > 0.5 for x in lost): problems.append(f"laps lose {max(lost, key=abs):.1f} s")
        warn = ["no pit boxes (data: upload the track again)"] if boxes is None else []
        return name, info, problems, sum(r.passes for r in racers), warn
    except Exception as e:   # noqa: BLE001 - one broken layout must not stop the others
        return name, "", [f"{type(e).__name__}: {e}"], 0, []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("roots", nargs="+", help="manager data folders (each with pace_lines/ and pace_pits/)")
    ap.add_argument("--cars", type=int, default=8)
    ap.add_argument("--laps", type=int, default=2)
    ap.add_argument("--pit-every", type=float, default=60.0)
    a = ap.parse_args()
    jobs = []
    for root in a.roots:
        for lay in sorted(Path(root).glob("pace_lines/*/*/fast_lane.ai")):
            jobs.append((root, lay.parent.parent.name, lay.parent.name, a.cars, a.laps, a.pit_every))
    bad = nodata = 0
    with ProcessPoolExecutor() as ex:
        for name, info, problems, passes, warn in ex.map(one, jobs):
            bad += bool(problems)
            nodata += bool(warn)
            print(f"{'FAIL' if problems else 'ok  '} {name:60s} {info} | passes {passes}" + (f" | {'; '.join(problems)}" if problems else "") + (f" | WARN {'; '.join(warn)}" if warn else ""), flush=True)
    print(f"\n{len(jobs) - bad}/{len(jobs)} layouts clean ({nodata} of them without pit boxes in the manager's data)")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
