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


def test_a_car_on_another_level_is_not_a_car_ahead(tmp_path):
    a, b = toy_field(tmp_path, 2)
    x, y, z, yaw, *rest = a.bot.pose()
    import math
    stub = lambda dy: (x + 5 * math.sin(yaw), y + dy, z + 5 * math.cos(yaw), yaw, *rest)   # 5 m dead ahead of the nose
    a.pace = 150.0
    b.bot.pose = lambda: stub(0.0)
    near = a.target([a, b])
    b.bot.pose = lambda: stub(7.0)   # the same place, on the bridge above
    assert a.target([a, b]) > near, "the bridge car must not brake the one underneath"


def test_a_stopped_car_on_the_line_is_passed_even_under_a_yellow(tmp_path, monkeypatch):
    monkeypatch.setattr(rs.rb, "PASS_MAX_CURV", 1.0)   # (the toy circle is a bend everywhere)
    racers = toy_field(tmp_path, 3)
    last = racers[-1]
    last.pace = 0.5
    last.limit = rs.rb.speed_profile(last.bot.fast, 0.5)
    st = rs.rb.RaceState()
    st.flag = "yellow"
    for r in racers:
        r.state = st
    for _ in range(int(240 / rs.DT)):
        for r in racers:
            r.step(rs.DT, racers)
    assert min(r.bot.laps for r in racers[:-1]) >= 1 and sum(r.passes for r in racers[:-1]) >= 1, "the field waits behind the stopped car until the green"


def test_a_moving_car_is_still_not_passed_under_a_yellow(tmp_path, monkeypatch):
    monkeypatch.setattr(rs.rb, "PASS_MAX_CURV", 1.0)
    racers = toy_field(tmp_path, 4)
    st = rs.rb.RaceState()
    st.flag = "yellow"
    for r in racers:
        r.state = st
    for _ in range(int(240 / rs.DT)):
        for r in racers:
            r.step(rs.DT, racers)
    assert sum(r.passes for r in racers) == 0


def _brake_check(tmp_path, monkeypatch, k):
    import math
    monkeypatch.setattr(rs.rb, "PASS_MAX_CURV", 1.0)
    racers = toy_field(tmp_path, 3)
    for r in racers:
        r.pace = 140.0
        r.limit = rs.rb.speed_profile(r.bot.fast, 140.0)
    st = rs.rb.RaceState()
    for r in racers:
        r.state = st
    leader = max(racers, key=lambda r: r.bot.s)   # (the car in front on the grid: the others follow it)
    closest = 9e9
    for i in range(int(120 / rs.DT)):
        if i == int(40 / rs.DT):
            leader.brake_k, leader.pace = k, 15.0
            leader.limit = rs.rb.speed_profile(leader.bot.fast, 15.0)
        for r in racers:
            r.step(rs.DT, racers)
        for a in racers:
            for b in racers:
                if a is not b:
                    pa, pb_ = a.bot.pose(), b.bot.pose()
                    closest = min(closest, math.hypot(pa[0] - pb_[0], pa[2] - pb_[2]))
    return closest


def test_a_car_that_brakes_twice_as_hard_as_expected_is_not_rear_ended(tmp_path, monkeypatch):
    assert _brake_check(tmp_path, monkeypatch, 2.0) > 1.8


def test_it_does_not_cut_in_front_of_a_car_coming_up_fast_from_behind(tmp_path, monkeypatch):
    a, b = toy_field(tmp_path, 2)
    a.bot.s, a.bot.lateral, a.bot.top = 100.0, 2.6, 100.0
    total = a.bot.fast.total
    monkeypatch.setattr(rs.rb, "fast_pos_of", lambda o: ((a.bot.s - 40.0) % total, 0.0))   # 40 m behind, on the line
    for speed, expect in ((160.0, True), (100.0, False)):
        b.bot.top = speed
        assert a._lane_busy(0.0, [a, b]) is expect


def test_several_bots_that_pit_together_all_stop_and_go_on(tmp_path, monkeypatch):
    import math
    monkeypatch.setattr(rs.rb, "PASS_MAX_CURV", 1.0)
    racers = toy_field(tmp_path, 4)
    for i, r in enumerate(racers):
        r.pit_every, r.stop_s = 30.0 + 2 * i, 5.0   # (nearly together: a queue in the lane)
    st = rs.rb.RaceState()
    for r in racers:
        r.state = st
    closest = 9e9
    for _ in range(int(600 / rs.DT)):
        for r in racers:
            r.step(rs.DT, racers)
        for a in racers:
            for b in racers:
                if a is not b and not (a.bot.parked or b.bot.parked):
                    pa, pb_ = a.bot.pose(), b.bot.pose()
                    closest = min(closest, math.hypot(pa[0] - pb_[0], pa[2] - pb_[2]))
    assert all(r.pits >= 2 for r in racers), [r.pits for r in racers]   # (the toy circle's pit lane merges into the track at a few metres: touching there is geometry, ops/adversarial_bots.py checks it on a real track)
    assert closest > 0.5, closest


def test_it_does_not_swing_into_the_lane_the_car_passing_it_has_chosen(tmp_path, monkeypatch):
    a, b = toy_field(tmp_path, 2)
    a.bot.s, a.bot.top, b.bot.top = 100.0, 140.0, 150.0
    total = a.bot.fast.total
    monkeypatch.setattr(rs.rb, "fast_pos_of", lambda o: ((a.bot.s - 31.0) % total, -0.8))   # 31 m behind: beyond the room a closing car is given
    b.bot.lateral_goal = -2.6
    b._passing = None
    assert a._lane_busy(-2.6, [a, b]) is False
    b._passing = a   # ... but it is passing US, on that side: the lane is taken, however far it still is
    assert a._lane_busy(-2.6, [a, b]) is True
    assert a._lane_busy(2.6, [a, b]) is False, "the other side stays free"


def test_overlap_sees_what_the_centre_distance_cannot():
    car = lambda x, z, yaw=0.0: (x, 0.0, z, yaw, 0.0, 0.0)   # yaw 0: nose along +z
    assert rs.overlap(car(0, 0), car(1.94, 0)) > 0, "side by side 1.94 m apart: the 1.95 m wide boxes touch (a 1.8 m centre threshold would call it clean)"
    assert rs.overlap(car(0, 0), car(2.4, 0)) < 0, "a clean pass"
    assert rs.overlap(car(0, 0), car(0, 4.0)) > 0, "bumper to bumper at 4 m: 4.6 m long cars overlap, far above the 1.8 m threshold"
    assert rs.overlap(car(0, 0), car(0, 5.0)) < 0
    assert rs.overlap(car(0, 0, 0.0), car(3.0, 0.0, 1.5708)) > 0, "a car crossing sideways in front of the other one: its length reaches"
    assert rs.rb.SIDE_M >= rs.CAR_W + 0.2, "the lane width the bots keep must leave a car's width plus a margin"


def test_overlap_is_symmetric_turned_and_a_hair_either_side_of_touching():
    car = lambda x, z, yaw=0.0: (x, 0.0, z, yaw, 0.0, 0.0)
    side = rs.CAR_W
    assert rs.overlap(car(0, 0), car(side - 1e-6, 0)) > 0 > rs.overlap(car(0, 0), car(side + 1e-6, 0))
    nose = rs.CAR_L
    assert rs.overlap(car(0, 0), car(0, nose - 1e-6)) > 0 > rs.overlap(car(0, 0), car(0, nose + 1e-6))
    for yaw in (0.0, 1.5707963, 1.5707964, 3.14159265):
        a, b = car(0, 0), car(2.0, 3.0, yaw)
        assert abs(rs.overlap(a, b) - rs.overlap(b, a)) < 1e-9, yaw
    assert rs.overlap(car(0, 0), car(rs.rb.SIDE_M, 0, 0.05)) < 0, "the lane the bots keep, with a car a little turned, is a gap"
