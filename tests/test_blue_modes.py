"""The three counters of the blue flag (time, corners, laps), the wait for room, the advice per track, several mandatory stops and the late join."""
import hashlib
import math

from app.live import trackshape
from app.live.field import Sample
from app.live.racecontrol import RaceControl
from app.rulebook import BlueRule, MandatoryPitRule

GEO = {"length_m": 4000.0, "corners": [(0.10, 0.12), (0.14, 0.16), (0.18, 0.20), (0.60, 0.62)]}   # tight at the start, long straights after


def smp(p, epoch=0):
    return Sample(p, epoch, 0, 0.0, 0.0)


def rc_with(**blue):
    rc = RaceControl.__new__(RaceControl)
    rule = {**BlueRule().model_dump(), **blue}
    rc.rules = {"blue": rule}
    rc.blue_since, rc.blue_ignored, rc.blue_from, rc.blue_epoch, rc.blue_room, rc.blue_at, rc.blue_geo = {}, set(), {}, {}, {}, {}, GEO
    rc.autoflags = type("A", (), {"blue": {(1, 2): 30.0}})()
    got = []
    rc._blue_offence = lambda a, b, r, now: got.append((a, b))
    return rc, got


def run(rc, mono, p, epoch=0):
    rc._blue_judge(mono, 0.0, True, {1: smp(p, epoch), 2: smp(p - 1.0)})


def test_a_rulebook_that_does_not_use_the_new_fields_is_the_same_document():
    assert set(BlueRule().model_dump()) == {"yield_s", "pace_margin_pct", "pace_laps", "ladder", "unserved_s"}
    assert "min_stops" not in MandatoryPitRule().model_dump() and BlueRule(mode="laps").model_dump()["mode"] == "laps"


def test_corners_count_the_ones_driven_even_across_the_line():
    rc, got = rc_with(mode="corners", yield_corners=2)
    run(rc, 0, 1.59)
    run(rc, 100, 1.63)          # one corner, and far more than yield_s: no offence
    assert not got and rc._blue_left((1, 2), rc.rules["blue"], 100) == (1, "c")
    run(rc, 101, 2.13)          # the line crossed, the next corner left behind
    assert got == [(1, 2)]


def test_laps_and_a_teleport_starts_the_count_again():
    rc, got = rc_with(mode="laps", yield_laps=1)
    run(rc, 0, 0.9)
    run(rc, 1, 1.2, epoch=1)
    assert not got
    run(rc, 2, 1.9, epoch=1)
    assert not got
    run(rc, 3, 2.01, epoch=1)
    assert got == [(1, 2)]


def test_no_offence_until_a_whole_straight_has_gone_by():
    rc, got = rc_with(yield_s=5, room_m=300)
    run(rc, 0, 0.13)
    run(rc, 60, 0.17)           # between two tight corners (80 m): no room
    run(rc, 61, 0.21)           # the long straight (0.20 to 0.60) begins
    run(rc, 90, 0.59)           # still on it, however long it takes
    assert not got
    run(rc, 91, 0.61)           # the corner at its end
    assert got == [(1, 2)]


def test_a_count_that_runs_out_far_into_a_straight_waits_for_the_next():
    rc, got = rc_with(yield_s=5, room_m=300)
    run(rc, 0, 0.30)
    run(rc, 60, 0.50)           # over, but 1200 m into the straight
    run(rc, 61, 0.61)
    assert not got
    run(rc, 62, 0.70)           # a whole one
    run(rc, 63, 1.11)           # its corner
    assert got == [(1, 2)]


def test_the_advice_per_track():
    assert trackshape.blue_advice(None)["mode"] == "time"
    assert trackshape.blue_advice(GEO)["mode"] == "time", "never more than a few hundred metres without a long straight"
    tight = {"length_m": 2000.0, "corners": [(i / 20, i / 20 + 0.02) for i in range(20)]}   # never more than 60 m straight
    assert trackshape.blue_advice(tight)["mode"] == "laps"
    street = {"length_m": 6000.0, "corners": [(i / 50, i / 50 + 0.015) for i in range(20)] + [(0.7, 0.72)]}
    advice = trackshape.blue_advice(street)
    assert advice["mode"] == "corners" and advice["yield_corners"] >= 19, advice


def test_late_join_lets_a_swap_back_in_and_keeps_a_new_car_out():
    from app.live.acsp import ACSPClient
    cl = ACSPClient.__new__(ACSPClient)
    cl.endurance_rules, cl.session, cl.session_t0, cl._raced = {"late_join_min": 10}, {"session_type": 3}, 1000.0, {0}
    assert not cl._too_late(1, 1000.0 + 500) and not cl._too_late(1, 1000.0 + 5000) and not cl._too_late(0, 1000.0 + 5000)
    assert cl._too_late(2, 1000.0 + 5000)
    cl._raced = None
    assert not cl._too_late(2, 1000.0 + 5000)


def test_a_shared_car_adds_up_its_stops_and_a_short_stop_does_not_count():
    rc = RaceControl.__new__(RaceControl)
    rule = {**MandatoryPitRule(min_stops=2, min_pit_s=20).model_dump()}
    rc.rules, rc._is_race, rc.pace_car, rc.shared_cars, rc._laps_of = {"mandatory_pit": rule}, lambda: True, None, frozenset({0}), {}
    rc.mpit_done, rc.mpit_charged, rc.mpit_compounds, rc.mpit_stops = set(), set(), {}, {}
    rc.audit, rc._bump = lambda *a, **k: None, lambda: None
    for guid, still, stops in (("A", 5, 0), ("A", 25, 1), ("B", 25, 2)):
        rc.audit_guids, rc._still_for = {0: guid}, {0: still}
        rc._mpit_visit(0, True, {"tyres": True})
        assert rc.mpit_stops.get("car:0", 0) == stops
    assert rc._mpit_marks()["made"] >= {"B"}


def test_initials_of_a_driver():
    from app.endurance import initials
    for name, want in (("Juan Arturo Pérez Rodríguez", "JP"), ("Juan Pérez", "JP"), ("Juan Pérez Rodríguez", "JP"), ("Juan de la Cruz", "JC"), ("Pablo", "PA"), ("  ", "")):
        assert initials(name) == want, name


def test_the_switch_off_keeps_the_settings_and_applies_none():
    from app import endurance
    saved = {"endurance_off": True, "endurance": {"max_stint_min": 10}, "classes": [1], "spectator_slots": 1, "entries": [{"spectator": True}]}
    assert endurance.active(saved) == {} and endurance.hub_view(saved, frozenset()) == {}
    assert endurance.active({**saved, "endurance_off": False})["classes"] == [1]


def test_a_track_without_a_straight_that_long_uses_the_main_one():
    from app.live import trackshape
    geo = {"length_m": 1000.0, "corners": [(0.10, 0.20), (0.50, 0.55), (0.80, 0.90)]}
    assert trackshape.room_straights(geo, 250) == trackshape.straights(geo, 250) != []
    assert trackshape.room_straights(geo, 5000) == [(0.90, 0.10)]                                   # the one that crosses the line
    assert trackshape.room_straights({"length_m": 1000.0, "corners": [(0.95, 0.05), (0.30, 0.40)]}, 5000) == [(0.40, 0.95)]   # the line in a corner: the longest
