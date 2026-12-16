"""No overtaking under a VSC / FCY (app/live/nopass.py): a pass that stays gives the passer 30 s to give the place back, or the penalty; obstacles and pit lane are no case."""

from app.live.field import Sample
from app.live.nopass import PassJudge

V = 100.0   # km/h of the cars unless said otherwise


def run(j, positions, seconds, t0, speeds=None, pit=(), flag=1, active=True, gens=None, dt=0.2):
    """positions: {car: fn(t) -> progress in laps} (t from t0). -> all events."""
    ev, t = [], t0
    while t - t0 < seconds:
        samples = {c: Sample(f(t - t0), 1, (gens or {}).get(c, 0), t, 0.0) for c, f in positions.items()}
        ev += j.step(t, flag, active, samples, speeds or {c: V for c in positions}, set(pit))
        t += dt
    return ev


def pass_at(t_pass, base=0.5, gap=0.01):   # car 2 starts `gap` behind car 1 and goes by it at t_pass, then stays ahead
    return lambda t: base - gap + (2 * gap) * min(1.0, max(0.0, (t - (t_pass - 1.0)) / 2.0)) if t > t_pass - 1.0 else base - gap


def test_a_pass_that_stays_opens_an_obligation_and_a_penalty_if_the_place_is_not_given_back():
    j = PassJudge()
    ev = run(j, {1: lambda t: 0.5, 2: pass_at(3.0)}, 10.0, 0.0)
    assert ev == [("open", 2, [1], 30)], ev
    ev = run(j, {1: lambda t: 0.5, 2: lambda t: 0.51}, 40.0, 10.0)
    assert [e for e in ev if e[0] == "due"] == [("due", 2, 0)] and j.log[-1]["car"] == 2, ev
    assert run(j, {1: lambda t: 0.5, 2: lambda t: 0.51}, 40.0, 50.0) == [], "once per car and flag"


def test_giving_the_place_back_clears_it_and_the_creditor_going_by_is_not_a_new_pass():
    j = PassJudge()
    run(j, {1: lambda t: 0.5, 2: pass_at(3.0)}, 6.0, 0.0)
    assert [o["car"] for o in j.open()] == [2]
    back = lambda t: 0.51 - 0.02 * min(1.0, t / 2.0)   # car 2 lifts and drops behind car 1 (0.49) over 2 s
    ev = run(j, {1: lambda t: 0.5, 2: back}, 12.0, 6.0)
    assert ("cleared", 2) in ev and not [e for e in ev if e[0] in ("open", "due")], ev
    assert run(j, {1: lambda t: 0.5, 2: lambda t: 0.49}, 60.0, 18.0) == []


def test_no_case_for_noise_slow_cars_the_pit_lane_the_grace_and_far_cars():
    assert run(PassJudge(), {1: lambda t: 0.5, 2: lambda t: 0.49 + (0.02 if (t % 2) > 1.6 else 0)}, 20.0, 0.0) == [], "ahead for 0.4 s then behind again: not a pass"
    assert run(PassJudge(), {1: lambda t: 0.5, 2: pass_at(3.0)}, 10.0, 0.0, speeds={1: 20.0, 2: V}) == [], "the passed car is slow: an obstacle"
    assert run(PassJudge(), {1: lambda t: 0.5, 2: pass_at(3.0)}, 10.0, 0.0, pit=[2]) == [], "in the pit lane"
    assert run(PassJudge(), {1: lambda t: 0.5, 2: pass_at(3.0)}, 10.0, 0.0, active=False) == [], "during the grace"
    assert run(PassJudge(), {1: lambda t: 0.5, 2: pass_at(3.0, gap=0.05)}, 10.0, 0.0) == [], "cars far apart are not compared"
    side = {1: lambda t: 0.5, 2: lambda t: 0.5 + 0.002 * (1 if (t % 1) < 0.5 else -1)}
    assert run(PassJudge(), side, 20.0, 0.0) == [], "side by side: neither ahead"


def test_a_new_driver_in_the_slot_a_teleport_and_a_new_flag_forget_the_order():
    j = PassJudge()
    run(j, {1: lambda t: 0.5, 2: lambda t: 0.49}, 3.0, 0.0)
    assert run(j, {1: lambda t: 0.5, 2: lambda t: 0.51}, 6.0, 3.0, gens={2: 1}) == [], "another driver: the order before is not his"
    j2 = PassJudge()
    run(j2, {1: lambda t: 0.5, 2: pass_at(3.0)}, 6.0, 0.0)
    assert j2.open()
    run(j2, {1: lambda t: 0.5, 2: lambda t: 0.51}, 1.0, 6.0, flag=2)
    assert j2.open() == [], "a new flag starts clean"


def test_the_registry_judges_passes_applies_the_flags_penalty_and_the_kill_switch_only_logs():
    from app.live.racecontrol import RACE_TYPE, RaceControl

    rc = RaceControl({"session_type": RACE_TYPE})
    rc.set_flag("vsc", 80, grace_s=5, now=1000.0)
    ev = _drive_rc(rc, 10.0, 45.0)
    kinds = [e["kind"] for e in ev]
    assert "pass_open" in kinds and "pass_due" in kinds, kinds
    assert [(p["car_id"], p["laps"]) for p in rc.penalties] == [(2, 3)] and rc.violations[-1]["car_id"] == 2
    rc2 = RaceControl({"session_type": RACE_TYPE})
    rc2.set_flag("fcy", 80, grace_s=5, now=1000.0)
    rc2.auto_off.add("pass")
    ev = _drive_rc(rc2, 10.0, 45.0)
    assert not rc2.penalties and all(e["applied"] is False for e in ev if e["kind"] == "pass_due"), "the kill switch: logged, nothing applied"


def _drive_rc(rc, t_open, seconds):
    out, t = [], 0.0
    while t < seconds:
        samples = {1: Sample(0.5, 1, 0, t, 0.0), 2: Sample(pass_at(8.0)(t), 1, 0, t, 0.0)}
        out += rc.pass_tick(samples, {1: V, 2: V}, t, 1000.0 + t)
        t += 0.2
    return out


def test_the_obligation_is_the_drivers_not_the_slots_and_a_dropped_back_passer_has_given_it_back():
    j = PassJudge()
    run(j, {1: lambda t: 0.5, 2: pass_at(3.0)}, 6.0, 0.0)
    assert [o["car"] for o in j.open()] == [2]
    ev = run(j, {1: lambda t: 0.5, 2: lambda t: 0.51}, 40.0, 6.0, gens={2: 1})
    assert [o for o in ev if o[0] == "due"] == [] and j.open() == [], "a new driver in the slot owes nothing of the old one's"
    far = PassJudge()
    run(far, {1: lambda t: 0.5, 2: pass_at(3.0)}, 6.0, 0.0)
    ev = run(far, {1: lambda t: 0.5, 2: lambda t: max(0.30, 0.51 - 0.1 * t)}, 20.0, 6.0)   # drops well back, 0.2 of a lap
    assert ("cleared", 2) in ev and not [e for e in ev if e[0] == "due"], "falling far behind is giving the place back too"


def test_cars_a_lap_apart_that_run_together_are_compared_on_the_track():
    j = PassJudge()
    ev = run(j, {1: lambda t: 2.5, 2: lambda t: pass_at(3.0)(t) - 1.0 + 0.0}, 10.0, 0.0)   # car 2 is a lap behind in the count and goes by car 1 on the track
    assert [e for e in ev if e[0] == "open"] == [("open", 2, [1], 30)], ev


def test_one_penalty_per_car_and_flag_whichever_judge_catches_him():
    from app.live.racecontrol import RACE_TYPE, RaceControl

    rc = RaceControl({"session_type": RACE_TYPE})
    rc.set_flag("vsc", 80, grace_s=5, now=1000.0)
    # the pace judge penalises car 2 first (100 km/h over a long time), then the pass judge finds the same car
    t = 0.0
    while t < 60.0:
        samples = {1: Sample(0.5, 1, 0, t, 0.0), 2: Sample(pass_at(8.0)(t), 1, 0, t, 0.0)}
        rc.pace_tick(samples, {1: 100.0, 2: 120.0}, t, 1000.0 + t)
        rc.pass_tick(samples, {1: 100.0, 2: 120.0}, t, 1000.0 + t)
        t += 0.2
    assert [(p["car_id"], p["laps"]) for p in rc.penalties].count((2, 3)) == 1, rc.penalties


def test_passing_a_damaged_car_crawling_far_under_the_others_is_never_owed_but_a_car_braking_for_a_moment_is():
    """2026-11-29, owner: passing a damaged car must never be penalised. A car under 60 % of the others' speed for 2 s is an obstacle (here 55 km/h with the others at 120, well over SLOW_KMH = 40)."""
    j = PassJudge()
    third = lambda t: 0.8   # a third car far away, at pace: the median of the others is 120
    sp = {1: 55.0, 2: 120.0, 3: 120.0}
    ev = run(j, {1: lambda t: 0.5, 2: pass_at(4.0), 3: third}, 10.0, 0.0, speeds=sp)
    assert not [e for e in ev if e[0] == "open"], ("a crawling damaged car is an obstacle", ev)
    j, ev, t = PassJudge(), [], 0.0   # car 1 brakes to 55 km/h for one second only, just as car 2 goes by
    pos = {1: lambda t: 0.5, 2: pass_at(3.0), 3: third}
    while t < 10.0:
        v1 = 55.0 if 3.0 <= t < 4.0 else 120.0
        ev += j.step(t, 1, True, {c: Sample(f(t), 1, 0, t, 0.0) for c, f in pos.items()}, {1: v1, 2: 120.0, 3: 120.0}, set())
        t += 0.2
    assert [e for e in ev if e[0] == "open"], ("slow for less than 2 s (a brake, a corner): the pass still counts", ev)
    j = PassJudge()
    run(j, {1: lambda t: 0.5, 2: pass_at(3.0), 3: third}, 6.0, 0.0)   # passed at pace: owed
    assert [o["car"] for o in j.open()] == [2]
    ev = run(j, {1: lambda t: 0.5, 2: lambda t: 0.51, 3: third}, 4.0, 6.0, speeds=sp)   # the creditor then slows to a crawl (damaged): nothing owed to it
    assert ("cleared", 2) in ev and not [e for e in ev if e[0] == "due"], ev


# --- 2026-12-16, owner: the audit of the 22 yellow penalties of OPR and Grid. Synthetic versions of the real cases (speeds as logged).

def drive(j, pos, speed, seconds, t0=0.0, gens=None):
    """pos / speed: {car: fn(t) -> progress / km/h}, t absolute. -> all events."""
    ev, t = [], t0
    while t < seconds:
        samples = {c: Sample(f(t), 1, (gens or {}).get(c, 0), t, 0.0) for c, f in pos.items()}
        ev += j.step(t, 1, True, samples, {c: f(t) for c, f in speed.items()}, set())
        t += 0.2
    return ev


def const(v):
    return lambda t: v


def opened(ev):
    return [e[1] for e in ev if e[0] == "open"]


def test_a_car_that_spun_and_is_accelerating_again_may_still_be_passed_for_a_while():
    v1 = lambda t: 30.0 if t < 1 else 50.0 if t < 7 else 130.0   # crawling, then back at pace at t=7
    sp = {1: v1, 2: const(120.0), 3: const(120.0)}
    pos = lambda t_pass: {1: const(0.5), 2: pass_at(t_pass), 3: const(0.8)}
    assert opened(drive(PassJudge(), pos(10.0), sp, 16.0)) == [], "3 s after it sped up: still the pass of a slow car"
    assert opened(drive(PassJudge(), pos(25.0), sp, 32.0)) == [2], "18 s later it is racing again: the pass counts"


def test_a_speeder_does_not_make_a_car_at_pace_look_slow():
    """Grid 2026-12-09: 3 cars, one at 227 passed one following the pace car at 115. The median said 115 was limping."""
    sp = {1: const(115.0), 2: const(227.0), 3: const(227.0)}
    assert opened(drive(PassJudge(), {1: const(0.5), 2: pass_at(8.0), 3: const(0.8)}, sp, 16.0)) == [2]


def test_a_field_that_is_standing_leaves_no_slow_memory():
    v = lambda t: 0.0 if t < 10 else 140.0
    j = PassJudge()
    drive(j, {1: const(0.5), 2: const(0.8), 3: const(0.2)}, {1: v, 2: v, 3: v}, 10.0)
    assert not j._slow_until


def test_retaking_a_place_from_a_car_that_was_told_to_give_it_back_is_free_even_if_the_debt_was_dropped():
    """OPR 2026-12-15 22:46: car 2 passed car 1, was told to give it back, car 1 went slow (debt dropped), car 1 retook and got the drive-through."""
    j = PassJudge()
    slow = {1: const(30.0), 2: const(120.0), 3: const(120.0)}
    fine = {c: const(120.0) for c in (1, 2, 3)}
    pos = {1: const(0.5), 2: pass_at(3.0), 3: const(0.8)}
    assert opened(drive(j, pos, fine, 6.0)) == [2]
    ev = drive(j, {1: const(0.5), 2: const(0.51), 3: const(0.8)}, slow, 9.0, t0=6.0)
    assert ("cleared", 2) in ev and j.open() == []
    retake = {1: lambda t: 0.49 + 0.01 * min(4.0, max(0.0, t - 25.0)), 2: const(0.51), 3: const(0.8)}
    assert opened(drive(j, retake, fine, 34.0, t0=9.0)) == [], "it was his place"


def test_the_right_to_retake_is_spent_once():
    j = PassJudge()
    fine = {c: const(120.0) for c in (1, 2, 3)}
    assert opened(drive(j, {1: const(0.5), 2: pass_at(3.0), 3: const(0.8)}, fine, 6.0)) == [2]
    back = {1: const(0.5), 2: lambda t: 0.51 - 0.02 * min(1.0, (t - 6.0) / 2.0), 3: const(0.8)}
    assert ("cleared", 2) in drive(j, back, fine, 14.0, t0=6.0), "given back the normal way"
    assert not j._reclaim, "the place is back with its owner: nothing left to reclaim"


def test_a_reconnected_driver_does_not_inherit_the_right_to_retake():
    j = PassJudge()
    fine = {c: const(120.0) for c in (1, 2, 3)}
    drive(j, {1: const(0.5), 2: pass_at(3.0), 3: const(0.8)}, fine, 6.0)
    drive(j, {1: const(0.5), 2: const(0.51), 3: const(0.8)}, {1: const(30.0), 2: const(120.0), 3: const(120.0)}, 9.0, t0=6.0)
    g = {1: 1}
    drive(j, {1: const(0.49), 2: const(0.51), 3: const(0.8)}, fine, 25.0, t0=9.0, gens=g)
    retake = {1: lambda t: 0.49 + 0.01 * min(4.0, max(0.0, t - 26.0)), 2: const(0.51), 3: const(0.8)}
    assert opened(drive(j, retake, fine, 36.0, t0=25.0, gens=g)) == [1]


def test_the_penalty_leaves_its_evidence():
    j = PassJudge(15.0)
    fine = {1: const(105.0), 2: const(150.0), 3: const(120.0)}
    ev = drive(j, {1: const(0.5), 2: pass_at(3.0), 3: const(0.8)}, fine, 30.0)
    assert [e[1] for e in ev if e[0] == "due"] == [2]
    assert j.log[-1]["evidence"] == {1: {"passer_kmh": 150, "passed_kmh": 105}}


def test_a_formation_is_not_judged_until_the_field_is_moving():
    """OPR 2026-12-15 22:46: the pole car was told it had passed two cars that started behind it, 4 s after the launch."""
    from app.live.racecontrol import RACE_TYPE, RaceControl

    rc = RaceControl({"session_type": RACE_TYPE})
    rc.pace_car = 9
    assert rc.start_formation()
    seen = []
    rc.yellowjudge.step = lambda now, fid, active, *a: seen.append(active) or []
    for t, v in [(1, 0.0), (2, 0.0), (3, 90.0), (4, 20.0)]:
        rc.yellow_tick({c: Sample(0.1 * c, 1, 0, t, 0.0) for c in (1, 2, 3)}, {1: v, 2: v, 3: v, 9: 100.0}, float(t), 1000.0 + t)
    assert seen == [False, False, True, True], "off while it stands (the pace car does not count), on from the launch, and it stays on"


def test_a_new_flag_does_not_inherit_how_long_a_car_had_been_slow():
    j = PassJudge()
    sp = {1: 55.0, 2: 120.0, 3: 120.0}
    drive(j, {1: const(0.5), 2: const(0.49), 3: const(0.8)}, {c: const(v) for c, v in sp.items()}, 5.0)
    assert j._slow_until
    j.step(5.2, 2, True, {c: Sample(p, 1, 0, 5.2, 0.0) for c, p in {1: 0.5, 2: 0.49, 3: 0.8}.items()}, sp, set())
    assert not j._slow_until and j._limp.get(1) == 5.2, "the 2 s start over under the new flag"
