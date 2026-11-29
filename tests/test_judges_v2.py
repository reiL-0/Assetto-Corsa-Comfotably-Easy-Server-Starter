"""The race judges after the review of the real races of 2026-11 (OPR and Grid Racing audits): no VSC on the grid of a restarted race, a car standing in the garage or in its pit box
never stops the green, a stopped car waits 20 s before the VSC, a pile-up is cars close together, the green of a VSC / FCY is timed (clear track -> "ENDING" -> green), and what a car gains during
the grace is never carried into the judging."""
from types import SimpleNamespace

import pytest

from app.live.acsp import ACSPClient
from app.live.field import Field, Sample
from app.live.incidents import cluster
from app.live.pacejudge import PaceDeltaJudge
from app.live.racecontrol import RaceControl
from app.rulebook import Neutralization

CARS = 6   # cars 0..4 race, car 5 is the pace car


def race(monkeypatch, t0=None, **over):
    rc = RaceControl({"session_type": 3})
    rc.neutralization_rule = {**Neutralization(**over).model_dump(), "category": ""}
    rc.set_pace_car(CARS - 1)
    rc.race_t0 = t0
    field, clock = Field(), [0.0]
    monkeypatch.setattr("app.live.racecontrol.time.monotonic", lambda: clock[0])

    def feed(t, speeds=None, cars=range(CARS), spline=None):
        clock[0] = t
        for c in cars:
            field.update(c, (spline or {}).get(c, .1), now=t)
        rc.incident_step({c: (speeds or {}).get(c, 180) for c in cars}, field, 1000 + t, connected=set(cars))
        return rc.take_green(field)

    return rc, feed


def run(feed, start, stop, speeds, **kw):
    return [feed(t, speeds, **kw) for t in range(start, stop)]


def test_grid_of_a_restarted_race_brings_no_vsc(monkeypatch):
    """2026-11-29: the race restarted with the cars still moving, then 60 s on the grid: VSC at the start and penalties for everybody."""
    rc, feed = race(monkeypatch, t0=1000 + 70)   # the lights go out at t=70
    feed(0, {c: 150 for c in range(5)})   # the old session's speeds arrive first
    run(feed, 1, 70, {c: 0 for c in range(5)})   # the countdown
    assert rc.flag == "green" and not rc.autoflags.log
    assert not rc.race_started(1000 + 72) and rc.race_started(1000 + 73)
    run(feed, 70, 100, {})   # the start
    assert rc.flag == "green"


def test_a_car_that_never_raced_never_brings_a_vsc_nor_blocks_the_green(monkeypatch):
    rc, feed = race(monkeypatch)
    run(feed, 0, 40, {4: 0})   # car 4 sits in the garage the whole time (a spectator)
    assert rc.flag == "green"
    run(feed, 40, 62, {4: 0, 2: 0})   # car 2 crashes: 20 s stopped
    assert rc.flag == "vsc"
    greens = run(feed, 62, 90, {4: 0})   # car 2 rejoins; car 4 still stands in the garage
    assert rc.flag == "green" and any(greens), "the garage car does not hold the VSC forever"


def test_the_vsc_waits_20_s_not_8(monkeypatch):
    rc, feed = race(monkeypatch)
    feed(0)
    run(feed, 1, 15, {2: 0})   # 14 s stopped: a spin the director used to take back at once
    assert rc.flag == "green"
    run(feed, 15, 23, {2: 0})
    assert rc.flag == "vsc"


def test_a_car_standing_in_its_pit_box_is_in_the_pits(monkeypatch):
    rc, feed = race(monkeypatch)
    feed(0)
    rc.boxed = {2}   # the manager saw it standing where a car appeared when it joined (its box): a pit stop of 60 s
    run(feed, 1, 70, {2: 0})
    assert rc.flag == "green"


def test_escape_to_the_pits_releases_the_green(monkeypatch):
    rc, feed = race(monkeypatch)
    feed(0)
    run(feed, 1, 23, {2: 0})
    assert rc.flag == "vsc"
    greens = [feed(t, {2: 0}, spline={2: .6}) for t in range(23, 50)]   # Escape: teleported to its box (the progress jumps: a new stretch) and standing still there
    assert rc.flag == "green" and any(greens), "a car that is not racing any more does not hold the VSC"


def test_timed_green_announces_then_shows_and_a_new_stop_cancels_it(monkeypatch):
    rc, feed = race(monkeypatch)
    feed(0)
    run(feed, 1, 23, {2: 0})
    assert rc.flag == "vsc"
    run(feed, 23, 34, {})   # clear for 10 s
    assert rc._green_go_at is not None and rc.flag == "vsc" and "TERMINA" in rc.notices[-1]["text"]
    feed(34, {3: 0})   # another car stops inside the countdown
    assert rc._green_go_at is None
    greens = run(feed, 35, 60, {})
    assert rc.flag == "green" and greens.count(True) == 1


def test_a_pile_up_is_cars_close_together():
    samples = {c: Sample(p, 1, 1, 0, 0, None) for c, p in {1: 0.10, 2: 0.11, 3: 0.12, 4: 0.60, 5: 0.995}.items()}
    assert cluster([1, 2, 3, 4], samples, 4000, 300) == [1, 2, 3]
    assert cluster([1, 4], samples, 4000, 300) in ([1], [4])
    assert cluster([1, 5], samples, 4000, 500) == [1, 5], "across the line"
    assert cluster([1, 4], samples, None, 300) == [1, 4], "no length: not checked"


def test_the_white_flag_brings_no_new_neutralization(monkeypatch):
    rc, feed = race(monkeypatch)
    feed(0)
    rc.set_flag("white", now=1000)
    run(feed, 1, 40, {2: 0})
    assert rc.flag == "white"


def test_no_pace_car_degrades_the_safety_car_to_a_full_course_yellow(monkeypatch):
    rc, feed = race(monkeypatch)
    rc.set_pace_car(None)
    feed(0)
    run(feed, 1, 70, {2: 0})   # immobile: the safety car is due, there is no pace car
    assert rc.flag in ("vsc", "fcy")


def test_pace_judge_does_not_carry_the_grace_into_the_judging():
    j = PaceDeltaJudge()
    s = lambda t: {1: Sample(0, 1, 1, t, 0, None)}
    out = []
    for i in range(0, 40):   # 200 km/h against a pace of 60 for 4 s, the grace ends at t=3
        t = i * 0.1
        out += j.step(t, 7, True, 60, 5, s(t), {1: 200 if t < 3 else 70}, set(), punish_from=3)   # (70: a hair over pace + band after the grace: it gains ~0.08 s, under the 0.2 s tolerance)
    assert not out, "fast inside the grace, nearly legal after it: the grace is not carried into the judging"


def test_acsp_learns_pit_boxes_and_forgets_old_speeds(monkeypatch):
    c = ACSPClient.__new__(ACSPClient)
    c.pit_anchors, c._anchor_pending, c.session, c.session_t0 = [], {3: 50}, {"session_type": 1}, 0
    c._learn_anchor({"car_id": 3, "velocity": [0, 0, 0], "pos": [10, 0, 20]})
    assert c.in_box([12, 0, 25], 10) and not c.in_box([40, 0, 20], 10)
    c._anchor_pending = {4: 100}
    c.session = {"session_type": 3}
    monkeypatch.setattr("app.live.acsp.time.time", lambda: 100)
    c.session_t0 = 200   # a race waiting for its lights: a joining car may stand on the grid
    c._learn_anchor({"car_id": 4, "velocity": [0, 0, 0], "pos": [500, 0, 500]})
    assert len(c.pit_anchors) == 1


def test_a_green_decided_by_another_look_is_never_shown_over_a_stopped_car(monkeypatch):
    rc, feed = race(monkeypatch)
    feed(0)
    run(feed, 1, 23, {2: 0})
    run(feed, 23, 40, {})
    assert rc.flag == "green"
    run(feed, 40, 62, {3: 0})
    assert rc.flag == "vsc"
    run(feed, 62, 73, {})   # announced
    rc._green_due = True   # (the lap callback's look decided it a moment ago)
    assert feed(73, {1: 0}) is False and rc.flag == "vsc", "a car stopped now: no green"


def test_the_timed_green_never_ends_a_vsc_the_director_put_out(monkeypatch):
    """2026-11-29 staging run: a director's VSC (a reason no judge sees) was taken back by the timed green 16 s later."""
    rc, feed = race(monkeypatch)
    feed(0)
    rc.set_flag("vsc", 60, grace_s=10, now=1001)   # the director's
    greens = run(feed, 1, 60, {})
    assert rc.flag == "vsc" and not any(greens) and not [n for n in rc.notices if "TERMINA" in n["text"]], "the track is clear, but it is the director's flag"
