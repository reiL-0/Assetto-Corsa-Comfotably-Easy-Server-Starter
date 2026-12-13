"""ops/race_sim.py: a field of race bots on a track's lines, in simulated time: nobody jumps, nobody touches, somebody overtakes.
Runs on the toy circle of test_pace_bot; with HLH_REAL_LINES=<folder with fast_lane.ai + pit_lane.ai> it also runs on a real track."""
import importlib.util
import os
import sys
from pathlib import Path

import pytest
import test_pace_bot as t

_spec = importlib.util.spec_from_file_location("race_sim", Path(__file__).resolve().parent.parent / "ops" / "race_sim.py")
rs = importlib.util.module_from_spec(_spec)
sys.modules["race_sim"] = rs
_spec.loader.exec_module(rs)


def toy_field(tmp_path, cars):
    base = t.make(tmp_path)
    racers = []
    for i in range(cars):
        bot = rs.pb.PaceBot(base.fast, base.pit)
        bot.grid(i)
        racers.append(rs.rb.RaceBot(bot, 110.0 + 12 * (i % 4)))
    return racers


def test_a_field_runs_without_jumps_or_touching_and_somebody_overtakes(tmp_path, monkeypatch):
    monkeypatch.setattr(rs.rb, "PASS_MAX_CURV", 1.0)   # (the toy circle is a bend everywhere)
    racers = toy_field(tmp_path, 6)
    st = rs.run(racers, 3, max_s=900)
    assert st["jump"] < 0.5, st
    assert st["closest"] > 1.8, st
    assert sum(r.passes for r in racers) >= 1, "nobody overtook anybody in 3 laps"


@pytest.mark.skipif(not os.environ.get("HLH_REAL_LINES"), reason="needs HLH_REAL_LINES=<a track's ai folder>")
def test_a_real_track_with_a_vsc_in_the_middle():
    racers = rs.build(Path(os.environ["HLH_REAL_LINES"]), 10, 140.0, 190.0)
    st = rs.run(racers, 3, flags=rs.parse_flags("vsc@120:80,green@170"))
    assert st["jump"] < 0.5 and st["closest"] > 1.8 and st["over"] < 3.0, st
