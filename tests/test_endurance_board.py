"""Endurance, phase 2: a car shared by several drivers (GUID «a;b») is ONE row of the board, whoever sits in it; every driver's stint is written down."""
from app import endurance
from app.live.board import LiveBoard  # noqa: E402

A, B, C = "76561190000000001", "76561190000000002", "76561190000000003"


def _conn(b, car, name, guid, now):
    b.apply({"type": "new_connection", "car_id": car, "driver_name": name, "driver_guid": guid, "car_model": "gt3", "car_skin": "s"}, now=now)


def _closed(b, car, now):
    b.apply({"type": "connection_closed", "car_id": car}, now=now)


def _lap(b, car, ms, now):
    b.apply({"type": "lap_completed", "car_id": car, "laptime_ms": ms, "cuts": 0, "leaderboard": [{"car_id": car, "laps": 1, "laptime_ms": ms}]}, now=now)


def _race(shared):
    b = LiveBoard()
    b.shared = frozenset(shared)
    b.apply({"type": "new_session", "session_type": 3, "name": "Race", "track": "spa", "track_config": ""}, now=0)
    return b


def test_shared_slots_are_the_ones_with_several_steam_ids():
    assert endurance.shared_slots([{"GUID": ""}, {"GUID": f"{A};{B}"}, {"GUID": A}, {}]) == {1}
    assert endurance.shared_slots(None) == frozenset()


def test_a_swap_in_a_shared_car_keeps_its_laps_and_writes_both_stints():
    b = _race({0})
    _conn(b, 0, "Ana", A, 10)
    _lap(b, 0, 100_000, 100)
    _closed(b, 0, 200)                  # Ana leaves the car in the pit...
    _conn(b, 0, "Beto", B, 230)         # ...and Beto takes it
    _lap(b, 0, 101_000, 330)
    rows = b.leaderboard(now=400)["ConnectedDrivers"]
    assert len(rows) == 1 and rows[0]["CarInfo"]["DriverName"] == "Beto" and rows[0]["TotalNumLaps"] == 2   # one car, two laps, the driver now in it
    assert b.leaderboard(now=400)["DisconnectedDrivers"] == []
    assert [(s["name"], s["start"], s["end"]) for s in b.drivers[0].stints] == [("Ana", 10, 200), ("Beto", 230, None)]


def test_without_a_shared_slot_the_next_driver_is_another_row():
    b = _race(set())
    _conn(b, 0, "Ana", A, 10)
    _lap(b, 0, 100_000, 100)
    _closed(b, 0, 200)
    _conn(b, 0, "Beto", B, 230)
    lb = b.leaderboard(now=400)
    assert [e["CarInfo"]["DriverName"] for e in lb["ConnectedDrivers"]] == ["Beto"] and [e["CarInfo"]["DriverName"] for e in lb["DisconnectedDrivers"]] == ["Ana"]


def test_the_same_driver_coming_back_opens_a_new_stint_and_a_sweep_answer_does_not():
    b = _race({0})
    _conn(b, 0, "Ana", A, 10)
    b.apply({"type": "new_connection", "answer": True, "car_id": 0, "driver_name": "Ana", "driver_guid": A, "car_model": "gt3", "car_skin": "s"}, now=20)
    assert len(b.drivers[0].stints) == 1                      # a sweep's answer about the same driver is not a new stint
    _closed(b, 0, 50)
    _conn(b, 0, "Ana", A, 60)
    assert [(s["start"], s["end"]) for s in b.drivers[0].stints] == [(10, 50), (60, None)]


def test_a_new_session_counts_the_time_at_the_wheel_from_its_start():
    b = _race({0})
    _conn(b, 0, "Ana", A, 10)
    b.apply({"type": "new_session", "session_type": 3, "name": "Race 2", "track": "spa", "track_config": ""}, now=500)
    assert [(s["name"], s["start"], s["end"]) for s in b.drivers[0].stints] == [("Ana", 500, None)]


# --- the entry list of an endurance event (league.session_for -> endurance.share_cars) ---
from app.schemas.servers import EntryIn


def _e(guid, team="", model="gt3", spectator=False):
    return EntryIn(model=model, driver_name=guid[-1], team=team, guid=guid, spectator=spectator)


def test_team_cars_make_one_slot_per_team_and_model_and_keep_the_order():
    es = [_e(A, "Rojo"), _e(B, "Azul"), _e(C, "rojo "), _e("76561190000000004", ""), _e("76561190000000005", "Rojo", "lmp2")]
    got = endurance.share_cars(es, True, 0)
    assert [(e.team, e.model, e.guid) for e in got] == [("Rojo", "gt3", f"{A};{C}"), ("Azul", "gt3", B), ("", "gt3", "76561190000000004"), ("Rojo", "lmp2", "76561190000000005")]
    assert endurance.share_cars(es, False, 0) == es   # without the switch the roster is as it was: a team is only a label


def test_spectators_share_a_pool_of_slots_with_the_same_list():
    es = [_e(A, "Rojo"), _e(B, spectator=True), _e(C, spectator=True), _e("76561190000000004", spectator=True)]
    got = endurance.share_cars(es, False, 2)
    assert [e.spectator for e in got] == [False, True, True]                       # 2 slots for 3 spectators, at the back
    assert {e.guid for e in got[1:]} == {f"{B};{C};76561190000000004"}              # each holds the whole list: whoever comes takes the free one
    assert [e.guid for e in endurance.share_cars(es, False, 0)] == [A, B, C, "76561190000000004"]   # 0 = one slot each, as before
    assert len(endurance.share_cars(es, False, 9)) == 4                            # never more slots than spectators


# --- phase 3: the time at the wheel ---
RULES = {"max_stint_min": 60, "min_drive_min": 30, "warn_before_min": 5}


def _swap_race():
    """Ana drives 70 min, the car waits 5 min, Beto drives 20 min (t in seconds)."""
    b = _race({0})
    _conn(b, 0, "Ana", A, 0)
    _closed(b, 0, 4200)
    _conn(b, 0, "Beto", B, 4500)
    return b


def _lapping(b, now):
    """Every stint of every car crossed the line each 100 s while it lasted (a car that keeps going: what uses up the lap of grace)."""
    for d in b.drivers:
        for st in d.stints:
            st["laps"] = [st["start"] + k * 100.0 for k in range(1, int(((st["end"] if st["end"] is not None else now) - st["start"]) // 100) + 1)]


def test_the_report_counts_each_drivers_time_and_flags_the_stint_over_the_limit():
    b = _swap_race()
    _lapping(b, 5700)
    car = endurance.report(b, RULES, 5700)[0]                       # Beto has had the car 20 min
    assert car["drive_s"] == {A: 4200, B: 1200} and car["current"] == B
    assert [(x["kind"], x["name"], x["seconds"]) for x in car["breaches"]] == [("max_stint", "Ana", 4200)]    # 70 min > 60: a breach right away; the minimum waits for the end
    final = endurance.report(b, RULES, 5700, final=True)[0]
    assert sorted((x["kind"], x["name"]) for x in final["breaches"]) == [("max_stint", "Ana"), ("min_drive", "Beto")]   # Beto drove 20 min of the 30 asked


def test_a_driver_who_reconnects_after_a_crash_keeps_one_run():
    b = _race({0})
    _conn(b, 0, "Ana", A, 0)
    _closed(b, 0, 1800)
    _conn(b, 0, "Ana", A, 1860)                                     # the same driver back: not a swap
    _lapping(b, 3700)
    car = endurance.report(b, {"max_stint_min": 50}, 3700)[0]
    assert len(car["runs"]) == 1 and car["runs"][0]["seconds"] == 1800 + 1840 and car["breaches"][0]["kind"] == "max_stint"   # 61 min of one run


def test_the_pit_reminder_comes_once_before_the_limit_and_once_when_it_is_over_and_again_for_the_next_driver():
    b = _race({0})
    _conn(b, 0, "Ana", A, 0)
    sent: set = set()
    assert endurance.remind(b, RULES, 3000, sent) == []                                  # 50 min of 60: not yet
    assert endurance.remind(b, RULES, 3100, sent) == []                                  # 51:40: the warning starts at 55
    got = endurance.remind(b, RULES, 3350, sent)                                         # 55:50: under 5 min left
    assert len(got) == 1 and got[0][0] == 0 and "PIT en" in got[0][1]
    assert endurance.remind(b, RULES, 3400, sent) == []                                  # the same warning does not repeat
    over = endurance.remind(b, RULES, 3700, sent)
    assert len(over) == 1 and "RELEVO AGOTADO" in over[0][1]
    _closed(b, 0, 3800)
    _conn(b, 0, "Beto", B, 3900)
    assert endurance.remind(b, RULES, 3950, sent) == []                                  # Beto starts clean
    assert len(endurance.remind(b, RULES, 3900 + 3400, sent)) == 1                       # and his own reminder goes too
    assert endurance.remind(b, None, 9999, set()) == [] and endurance.remind(b, {"max_stint_min": 0}, 9999, set()) == []   # no rule, no reminder


def test_the_rules_are_kept_by_apply_and_the_report_needs_a_running_server():
    from test_session import FORM, V, _install, _server, api
    _install()
    sid = _server()
    r = api.post(f"{V}/servers/{sid}/apply", json={**FORM, "endurance": {"max_stint_min": 45, "min_drive_min": 20}, "team_cars": True, "spectator_slots": 2})
    assert r.status_code == 200
    assert api.post(f"{V}/servers/{sid}/apply", json={**FORM, "endurance": {"max_stint_min": 9999}}).status_code == 422    # a stint longer than 12 h is a typo
    assert api.get(f"{V}/servers/{sid}/endurance").status_code == 409                                                       # nobody running: no board to report


def test_qa_a_driver_who_never_sat_in_the_car_is_short_and_a_late_look_says_stint_over_first():
    b = _swap_race()
    car = endurance.report(b, RULES, 5700, final=True, slots={0: [A, B, C]})
    assert ("min_drive", C, 0) in [(x["kind"], x["guid"], x["seconds"]) for x in car[0]["breaches"]]      # C is in the car's list and never drove
    assert endurance.report(_race({1}), RULES, 100, final=True, slots={1: [A, B]})[0]["breaches"][0]["seconds"] == 0   # a car nobody ever sat in
    b2 = _race({0})
    _conn(b2, 0, "Ana", A, 0)
    first = endurance.remind(b2, RULES, 3700, set())                                                     # the first look is already past the limit
    assert len(first) == 1 and "RELEVO AGOTADO" in first[0][1]
    sent: set = set()
    endurance.remind(b2, RULES, 3350, sent)
    b2.apply({"type": "new_session", "session_type": 3, "name": "Race 2", "track": "spa", "track_config": ""}, now=4000)
    assert len(endurance.remind(b2, RULES, 4000 + 3350, sent)) == 1                                       # the next session's run is not the old one: its warning goes again


def test_qa_a_shared_car_never_takes_the_driver_of_another_car():
    b = _race({0, 1})
    _conn(b, 0, "Ana", A, 0)
    _conn(b, 1, "Beto", B, 0)
    _closed(b, 0, 100)
    _conn(b, 1, "Ana", A, 150)                    # the same Steam ID turns up in the other shared car: car 1 takes it as its driver, car 0 and its laps stay
    assert sorted((d.car_id, d.name) for d in b.drivers) == [(0, "Ana"), (1, "Ana")]


def test_the_public_board_says_who_has_driven_a_shared_car_and_for_how_long():
    b = _swap_race()                                              # Ana 70 min, Beto since 4500
    lb = endurance.annotate(b.leaderboard(now=5700), b.drivers, b.shared, 5700)
    e = lb["ConnectedDrivers"][0]
    assert e["Drivers"] == [{"name": "Ana", "seconds": 4200}, {"name": "Beto", "seconds": 1200}] and e["StintS"] == 1200
    other = _race(set())                                          # a car that is not shared carries none of it
    _conn(other, 0, "Ana", A, 0)
    assert "Drivers" not in endurance.annotate(other.leaderboard(now=10), other.drivers, other.shared, 10)["ConnectedDrivers"][0]


def test_a_car_short_of_driver_swaps_is_reported_only_at_the_end():
    b = _swap_race()                                                          # Ana, then Beto: one swap
    rules = {"min_swaps": 2}
    assert endurance.report(b, rules, 5700)[0]["breaches"] == []              # the race is not over: there is still time
    assert endurance.report(b, rules, 5700, final=True)[0]["breaches"] == [{"kind": "min_swaps", "swaps": 1, "limit": 2}]
    assert endurance.report(b, {"min_swaps": 1}, 5700, final=True)[0]["breaches"] == []
    empty = endurance.report(_race({1}), rules, 100, final=True, slots={1: [A, B]})
    assert [x for c in empty for x in c["breaches"]] == [{"kind": "min_swaps", "swaps": 0, "limit": 2}]   # nobody ever sat in it: once, not twice


def test_the_swap_banners_say_how_many_are_done_and_warn_when_the_race_ends():
    b = _swap_race()                                                          # one swap so far
    b.session = {**(b.session or {}), "session_type": 3, "laps": 100, "time_min": 0}
    car = b.drivers[0]
    assert endurance.swaps_due(b, {"min_swaps": 3}, 5700, set()) == []         # their script has not spoken yet: no banner to draw
    car.stints[-1]["verified"] = True
    sent: set = set()
    assert endurance.swaps_due(b, {"min_swaps": 3}, 5700, sent) == [(0, "RELEVOS 1 de 3")]
    assert endurance.swaps_due(b, {"min_swaps": 3}, 5710, sent) == []          # once per run
    car.laps = 80
    assert endurance.swaps_due(b, {"min_swaps": 3}, 5720, sent) == [(0, "RELEVOS PENDIENTES: 2 · entra a boxes y cede el coche")]
    assert [t for _, t in endurance.swaps_due(b, {"min_swaps": 1}, 5730, set())] == ["RELEVOS 1 de 1"]   # complete: nothing pending
    car.laps = 0
    b.session.update(laps=0, time_min=360, elapsed_ms=(360 - 21) * 60_000); b.session_at = 5700
    assert len(endurance.swaps_due(b, {"min_swaps": 3}, 5700, set())) == 1    # 21 min left: not yet
    assert len(endurance.swaps_due(b, {"min_swaps": 3}, 5700 + 90, set())) == 2
    car.laps = 80; b.session.update(laps=100)
    car.stints[-1].update(verified=False, start=5700)
    assert endurance.swaps_due(b, {"min_swaps": 3}, 5710, set()) == []         # who sits there is not known yet
    assert len(endurance.swaps_due(b, {"min_swaps": 3}, 5770, set())) == 1     # no script after a minute: the pending notice goes anyway
    b.session["session_type"] = 1
    assert endurance.swaps_due(b, {"min_swaps": 3}, 5700, set()) == []         # practice


def test_a_stint_over_its_limit_is_a_breach_only_after_the_lap_of_grace():
    b = _race({0})
    _conn(b, 0, "Ana", A, 0)
    st = b.drivers[0].stints[-1]
    rules = {"max_stint_min": 10}                                              # 600 s, laps of 100 s
    kinds = lambda now: [x["kind"] for x in endurance.report(b, rules, now)[0]["breaches"]]
    st["laps"] = [float(t) for t in range(100, 701, 100)]                      # crossed at 700: the lap in progress at the limit is over
    assert kinds(750) == []
    st["laps"].append(800.0)                                                   # the whole lap of grace is done: still the minute to reach the box
    assert kinds(850) == []
    assert kinds(900) == ["max_stint"]


def test_the_boards_own_lap_events_feed_the_lap_of_grace():
    b = _race({0})
    _conn(b, 0, "Ana", A, 0)
    for k in range(1, 9):
        b.apply({"type": "lap_completed", "car_id": 0, "laptime_ms": 100_000, "cuts": 0, "leaderboard": [], "grip_level": 1.0}, now=k * 100.0)
    assert [x["kind"] for x in endurance.report(b, {"max_stint_min": 10}, 900)[0]["breaches"]] == ["max_stint"]
