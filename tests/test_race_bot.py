"""ops/race_bot.py: a bot that drives like a traffic bot (corners, queueing, pit stop) on the toy track of test_pace_bot."""
import importlib.util
import math
import sys

import pytest
from pathlib import Path

import test_pace_bot as t

_spec = importlib.util.spec_from_file_location("race_bot", Path(__file__).resolve().parent.parent / "ops" / "race_bot.py")
rb = importlib.util.module_from_spec(_spec)
sys.modules["race_bot"] = rb
_spec.loader.exec_module(rb)
pb = rb.pb
DT = 1 / 18


@pytest.fixture(autouse=True)
def _toy_track_is_one_long_bend(monkeypatch):
    monkeypatch.setattr(rb, "PASS_MAX_CURV", 1.0)   # (the toy circle is a bend all the way round: passes may start anywhere; the straight-only rule has its own test)


def racer(tmp_path, pace=200.0, **kw):
    bot = t.make(tmp_path)
    r = rb.RaceBot(bot, pace, **kw)
    return r


def test_the_corner_limits_the_speed_and_it_brakes_before_it_not_in_it(tmp_path):
    r = racer(tmp_path, 200.0)
    cap = math.sqrt(rb.A_LAT * t.R) * 3.6   # a circle of radius R: the same corner all the way round
    assert max(r.limit) <= cap + 3 and min(r.limit) > 100, (min(r.limit), max(r.limit), cap)   # (the toy circle's closing segment is a little tighter)
    r.bot.path, r.bot.s, r.bot.parked = "fast", 10.0, False
    worst = 0.0
    for _ in range(int(90 / DT)):
        prev = r.kmh
        r.step(DT)
        worst = max(worst, prev - r.kmh)
    assert r.kmh <= cap + 1, "never faster than the corner allows"
    assert worst <= rb.A_BRAKE * 3.6 * DT + 1e-6, "it never slows down by more than its braking"


def yellow(r):
    r.state.flag = "yellow"   # (no passing under a yellow)
    return r


def test_a_fast_bot_queues_behind_a_slow_one_without_driving_through_it(tmp_path):
    slow, fast = yellow(racer(tmp_path, 90.0)), yellow(racer(tmp_path, 150.0))
    for r, s in ((slow, 60.0), (fast, 10.0)):
        r.bot.path, r.bot.s, r.bot.parked = "fast", s, False
    field = [slow, fast]
    tightest = 1e9
    for _ in range(int(120 / DT)):
        for r in field:
            r.step(DT, field)
        tightest = min(tightest, (slow.bot.s - fast.bot.s) % slow.bot.fast.total)
    assert tightest > 4.0, f"it ran into the car in front ({tightest:.1f} m)"
    assert abs(fast.kmh - slow.kmh) < 8, "it settles at the pace of the car in front"


def test_a_pit_stop_comes_in_waits_in_its_box_and_goes_on_racing(tmp_path):
    r = racer(tmp_path, 120.0, pit_every_s=30.0, stop_s=10.0)
    r.bot.path, r.bot.s, r.bot.parked = "fast", 10.0, False
    seen_parked, laps, parked_for = False, 0, 0.0
    for _ in range(int(400 / DT)):
        if r.step(DT):
            laps += 1
        if r.bot.parked and r.bot.in_pit:
            seen_parked = True
            parked_for += DT
    assert seen_parked and r.pits >= 1, "it stopped in its box"
    assert 9 <= parked_for / max(r.pits, 1) <= 16, parked_for / max(r.pits, 1)   # ~stop_s each (the last one may be cut)
    assert laps >= 4 and r.pits >= 2, "and it went on racing between the stops"


def test_it_brakes_in_time_for_a_stopped_car_and_a_new_session_forgets_a_pending_stop(tmp_path):
    stopped, fast = racer(tmp_path, 200.0), racer(tmp_path, 200.0, pit_every_s=1.0)
    stopped.bot.path, stopped.bot.s, stopped.bot.parked, stopped.bot.top = "fast", 300.0, False, 0.0
    fast.bot.path, fast.bot.s, fast.bot.parked = "fast", 10.0, False
    tightest = 1e9
    for _ in range(int(40 / DT)):
        fast.step(DT, [stopped, fast])
        if not fast.bot.in_pit:   # (it may pass the stopped car beside it, so the distance is the real one, not along the line)
            (ax, _, az, *_), (bx, _, bz, *_) = stopped.bot.pose(), fast.bot.pose()
            tightest = min(tightest, math.hypot(ax - bx, az - bz))
    fast.reset()
    assert tightest > 2.2 and fast.bot.parked and not fast.want_pit and fast.since_pit == 0.0


def test_a_fast_bot_passes_a_slow_one_beside_it_and_goes_back_to_its_line(tmp_path):
    slow, fast = racer(tmp_path, 90.0), racer(tmp_path, 150.0)
    for r, s in ((slow, 60.0), (fast, 10.0)):
        r.bot.path, r.bot.s, r.bot.parked = "fast", s, False
    field, closest, back = [slow, fast], 1e9, False
    for _ in range(int(150 / DT)):
        for r in field:
            r.step(DT, field)
        (ax, _, az, *_), (bx, _, bz, *_) = slow.bot.pose(), fast.bot.pose()
        closest = min(closest, math.hypot(ax - bx, az - bz))
        back = back or (fast.passes >= 1 and abs(fast.bot.lateral) < 0.2)
    assert fast.passes >= 1, "it passed"
    assert closest > 2.2, f"it passed through the other car's side ({closest:.1f} m apart)"
    assert back, "and it went back to its line after the pass"


def test_it_does_not_pass_under_a_vsc_and_keeps_under_its_pace(tmp_path):
    slow, fast = racer(tmp_path, 90.0), racer(tmp_path, 150.0)
    for r, s in ((slow, 60.0), (fast, 10.0)):
        r.bot.path, r.bot.s, r.bot.parked = "fast", s, False
        r.state.flag, r.state.pace_kmh = "vsc", 70.0
    for _ in range(int(60 / DT)):
        for r in (slow, fast):
            r.step(DT, [slow, fast])
    assert fast.bot.lateral == 0.0 and fast.passes == 0
    assert fast.kmh <= 70.0 * 0.97 + 1.0, fast.kmh


def _on_line(r, s, top=0.0):
    r.bot.path, r.bot.s, r.bot.parked, r.bot.top = "fast", s, False, top
    return r


def test_two_followers_never_take_the_same_side_of_a_slow_car(tmp_path):
    slow, a, b = _on_line(racer(tmp_path, 90.0), 80.0, 90.0), _on_line(racer(tmp_path, 150.0), 40.0, 150.0), _on_line(racer(tmp_path, 150.0), 44.0, 150.0)
    field, worst = [slow, a, b], 1e9
    for _ in range(int(40 / DT)):
        for r in field:
            r.step(DT, field)
        for x, y in ((a, b), (a, slow), (b, slow)):
            (px, _, pz, *_), (qx, _, qz, *_) = x.bot.pose(), y.bot.pose()
            worst = min(worst, math.hypot(px - qx, pz - qz))
    assert worst > 2.0, f"two cars came {worst:.1f} m apart"


def test_a_pass_is_not_counted_when_the_slow_car_goes_into_the_pits_or_pulls_away(tmp_path):
    slow, fast = _on_line(racer(tmp_path, 90.0), 60.0, 90.0), _on_line(racer(tmp_path, 150.0), 20.0, 150.0)
    field = [slow, fast]
    for _ in range(int(2 / DT)):
        for r in field:
            r.step(DT, field)
    assert fast._passing is slow
    slow.bot.path = "pit"   # it turned into the pit lane
    fast.step(DT, field)
    assert fast._passing is None and fast.passes == 0


def test_a_vsc_with_no_pace_read_yet_still_slows_the_car(tmp_path):
    r = _on_line(racer(tmp_path, 150.0), 20.0, 150.0)
    r.state.flag, r.state.pace_kmh = "vsc", 0.0
    for _ in range(int(30 / DT)):
        r.step(DT, [r])
    assert r.kmh <= 150.0 * 0.5 + 1.0, r.kmh


def test_the_car_stays_off_the_line_until_the_lane_beside_it_is_free(tmp_path):
    a, b = _on_line(racer(tmp_path, 150.0), 50.0, 100.0), _on_line(racer(tmp_path, 100.0), 50.0, 100.0)
    a.bot.lateral = a.bot.lateral_goal = 2.6   # A is passing B on the left
    a.state.flag = "yellow"
    a.decide_pass([a, b])
    assert a.bot.lateral_goal == 2.6, "a yellow flag must not push A back onto B"
    b.bot.s += 80.0   # B is far now
    a.decide_pass([a, b])
    assert a.bot.lateral_goal == 0.0


def test_a_pass_does_not_start_in_a_bend(tmp_path, monkeypatch):
    monkeypatch.setattr(rb, "PASS_MAX_CURV", 0.006)
    slow, fast = _on_line(racer(tmp_path, 90.0), 60.0, 90.0), _on_line(racer(tmp_path, 150.0), 20.0, 150.0)
    for _ in range(int(30 / DT)):
        for r in (slow, fast):
            r.step(DT, [slow, fast])
    assert fast.bot.lateral == 0.0 and fast.passes == 0   # (a circle of the toy's radius is far over the limit everywhere)


def test_a_start_waits_for_the_lights_and_a_jump_start_moves_before_them(tmp_path):
    honest, jumper = racer(tmp_path, 150.0), racer(tmp_path, 150.0)
    jumper.jump_s = 1.5
    for r, slot in ((honest, 1), (jumper, 0)):   # (the jumper is on pole: a car behind a still one cannot move before it)
        r.reaction_s = 0.3
        r.start_race(10.0, slot)   # 10 s of countdown
    first = {}
    for k in range(int(14 / DT)):
        for name, r in (("honest", honest), ("jumper", jumper)):
            r.step(DT, [honest, jumper])
            if r.bot.top > 1.0:
                first.setdefault(name, k * DT)
    assert abs(first["honest"] - (10.0 + 0.3)) < 0.3, first   # (it goes at the lights plus its reaction, not before)
    assert abs(first["jumper"] - (10.0 + 0.3 - 1.5)) < 0.3, first   # (1.5 s early: what the judge of the false start has to see)
    assert honest.moved_at is not None and jumper.moved_at < honest.moved_at - 1.4


def test_a_pass_against_a_stopped_car_started_far_away_does_not_flicker(tmp_path):
    """Gemini QA: it starts a pass at 45 + 1.5 x closing m but aborted at 90 m: at 220 km/h against a stopped car the goal flipped every tick."""
    stopped, fast = _on_line(racer(tmp_path, 200.0), 600.0, 0.0), _on_line(racer(tmp_path, 220.0), 20.0, 220.0)
    goals = []
    for _ in range(int(6 / DT)):
        fast.step(DT, [stopped, fast])
        goals.append(fast.bot.lateral_goal)
    flips = sum(1 for a, b in zip(goals, goals[1:]) if a != b)
    assert flips <= 2, f"the lateral goal changed {flips} times in 6 s: {goals[:12]}"


def test_a_car_beside_it_does_not_hide_the_slow_car_ahead(tmp_path):
    beside, slow, me = _on_line(racer(tmp_path, 150.0), 20.0, 150.0), _on_line(racer(tmp_path, 90.0), 60.0, 90.0), _on_line(racer(tmp_path, 150.0), 20.0, 150.0)
    beside.bot.lateral = beside.bot.lateral_goal = 2.6   # level with us, in the other lane
    me.decide_pass([beside, slow, me])
    assert me._passing is slow, "it only looked at the nearest car, which was beside it"
