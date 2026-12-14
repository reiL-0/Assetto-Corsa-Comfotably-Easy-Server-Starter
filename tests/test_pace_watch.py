"""The safety net of the pace car: stuck or silent while it leads a caution = sent to the pits by itself (RaceControl.pace_watch)."""
from app.live import racecontrol as live_rc


def _leading():
    rc = live_rc.RaceControl({"session_type": 3})
    rc.pace_car, rc.pace_out = 9, True
    return rc


def test_a_pace_car_still_leaving_the_pits_gets_longer():
    rc = _leading()
    assert rc.pace_watch({}, {9: 0.0}, 0.0) is None
    assert rc.pace_watch({}, {9: 0.0}, live_rc.PACE_STUCK_S + 5) is None, "it has not moved yet: it is leaving"
    assert rc.pace_watch({}, {9: 0.0}, live_rc.PACE_LEAVE_S) == "stuck", "but not forever"


def test_stuck_pace_car_goes_to_the_pits_after_the_grace():
    rc = _leading()
    assert rc.pace_watch({}, {9: 90.0}, 0.0) is None   # (it has been leading: now it stops)
    assert rc.pace_watch({}, {9: 2.0}, 1.0) is None
    assert rc.pace_watch({}, {9: 2.0}, live_rc.PACE_STUCK_S - 1) is None, "not before the grace"
    assert rc.pace_watch({}, {9: 80.0}, live_rc.PACE_STUCK_S) is None and rc._pace_bad is None, "moving again clears it"
    assert rc.pace_watch({}, {9: 2.0}, 100.0) is None
    assert rc.pace_watch({}, {9: 2.0}, 100.0 + live_rc.PACE_STUCK_S) == "stuck"
    assert rc.pace_park and rc.pace_car_state()["mode"] == "in" and not rc.pace_car_in, "it goes back, no restart armed"
    assert rc.pace_watch({}, {9: 2.0}, 500.0) is None, "once is enough"


def test_silent_pace_car_goes_to_the_pits_too():
    rc = _leading()
    assert rc.pace_watch({}, {}, 0.0) is None
    assert rc.pace_watch({}, {}, live_rc.PACE_SILENT_S) == "silent" and rc.pace_park


def test_it_only_watches_a_pace_car_that_leads():
    rc = live_rc.RaceControl({"session_type": 3})
    assert rc.pace_watch({}, {}, 0.0) is None and rc.pace_watch({}, {}, 999.0) is None, "no pace car"
    rc.pace_car = 9
    assert rc.pace_watch({}, {9: 0.0}, 0.0) is None and rc.pace_watch({}, {9: 0.0}, 999.0) is None, "not out (waiting in the pits)"
    rc.pace_out, rc.pace_car_in = True, True
    assert rc.pace_watch({}, {9: 0.0}, 0.0) is None and rc.pace_watch({}, {9: 0.0}, 999.0) is None, "already coming in"
    rc.pace_car_in = False
    rc.pace_car = 8
    assert rc.pace_watch({}, {8: 0.0}, 0.0) is None
    rc.pace_car = 7   # another pace car: the clock starts again
    assert rc.pace_watch({}, {7: 0.0}, live_rc.PACE_STUCK_S + 1) is None


def test_pace_source_decides_the_pace_car_a_session_names(monkeypatch):
    from app.config import settings
    from app.services import server_service as ss
    monkeypatch.setattr(settings, "pace_bot_steam_id", "76561198000000099")
    s = {"pace_steam_id": "76561198000000001"}
    assert ss.pace_guid_of(s) == "76561198000000001", "an old session without the setting is real"
    assert ss.pace_guid_of({**s, "pace_source": "real"}) == "76561198000000001"
    assert ss.pace_guid_of({**s, "pace_source": "bot"}) == "76561198000000099"
    assert ss.pace_guid_of({**s, "pace_source": "off"}) is None
    monkeypatch.setattr(settings, "pace_bot_steam_id", "")
    assert ss.pace_guid_of({**s, "pace_source": "bot"}) is None, "a bot nobody configured names nobody"
    assert ss.pace_guid_of(None) is None


def test_the_adapter_gives_the_watch_the_speed_of_a_non_racing_pace_car(monkeypatch):
    """The pace car is a non-racing guid: the speeds of the cars that race leave it out, and the watch must still see it (or it would be 'silent' and sent to the pits while it leads)."""
    import time
    from types import SimpleNamespace
    from app import racecontrol as monitor
    from app.live.acsp import ACSPClient
    guid = "76561190000000009"
    client = ACSPClient(843)
    client.session = {"session_type": 3}
    client.cars[2] = {"driver_guid": guid, "velocity": [30, 0, 0]}   # 108 km/h, fresh
    client.field.update(2, 0.2)
    rc = live_rc.RaceControl(client.session)
    seen = []
    monkeypatch.setattr(rc, "pace_watch", lambda samples, speeds, mono: seen.append(dict(speeds)))
    for name in ("autoflags_tick", "pass_tick", "pace_tick"):
        monkeypatch.setattr(rc, name, lambda *a: [])
    monkeypatch.setattr(monitor.supervisor, "live", lambda: [SimpleNamespace(server_id=843, acsp=client)])
    monkeypatch.setattr(monitor, "state_of", lambda *a, **k: rc)
    monkeypatch.setattr(monitor, "_non_racing_guids", lambda now: frozenset({guid}))
    monkeypatch.setattr(monitor, "flag_modes_peek", lambda sid: {"blue": "shadow", "danger": "shadow"})
    monitor.autoflags_tick(time.time())
    assert seen and 2 in seen[0] and seen[0][2] > 100, seen


def test_a_car_whose_hub_went_silent_before_the_deployment_is_not_punished_by_the_pace_judge(monkeypatch):
    rc = live_rc.RaceControl({"session_type": 3})
    rc.vsc_start = 100.0
    rc.hub_alive(4, 50.0)    # spoke, then went silent BEFORE the VSC (it never got the flag)
    rc.hub_alive(5, 105.0)   # spoke after the deployment (it has the flag in memory)
    assert rc.hub_blind(4, 130.0) and not rc.hub_blind(5, 130.0) and not rc.hub_blind(6, 130.0), "never heard = judged as always"
    assert not rc.hub_blind(4, 55.0), "a short silence is not a lost link"
    rc.flag, rc.pace_kmh = "vsc", 60
    monkeypatch.setattr(rc.pacedelta, "step", lambda *a, **k: [{"car": c, "generation": 0, "level": 1, "speed_kmh": 90} for c in (4, 5, 6)])
    found = rc.pace_tick({}, {}, 0.0, 130.0)
    assert sorted(d["car"] for d in found) == [5, 6], "the blind one is logged, not punished"


def test_a_drive_through_pass_takes_the_penalty_out_of_the_list_and_a_stop_does_not():
    rc = live_rc.RaceControl({"session_type": 3})
    rc.add_penalty(4, 3); rc.add_penalty(5, 3)
    t0 = rc.clock.time()
    rc.report_pit(4, True, now=t0 + 5, kmh=60.0); rc.report_pit(4, False, now=t0 + 15)   # a drive-through pass
    assert [p["car_id"] for p in rc.penalties] == [5], "served: gone, the other car's stays"
    rc.add_penalty(4, 2)   # a new one for the same car can be issued again
    t1 = rc.clock.time()
    rc.report_pit(4, True, now=t1 + 5, kmh=0.0); rc._visit_stopped.add(4); rc.report_pit(4, False, now=t1 + 30)   # a visit with a stop serves no drive-through
    assert 4 in [p["car_id"] for p in rc.penalties]


def test_the_pace_car_state_carries_its_pit_box_on_the_ground(tmp_path, monkeypatch):
    import json
    from app import pitentry
    from app.live import racecontrol as m
    f = tmp_path / "boxes.json"
    f.write_text(json.dumps({"9": [10.0, 1.0, -20.5], "3": [1.0, 0.0, 2.0]}))
    monkeypatch.setattr(pitentry, "boxes_path", lambda track, config: f)
    m._box_cache.clear()
    rc = m.RaceControl({"session_type": 3, "track": "imola", "track_config": ""})
    rc.pace_car, rc.pace_out = 9, True
    assert rc.pace_car_state()["box"] == [10.0, -20.5]
    rc.pace_car = 7
    assert "box" not in rc.pace_car_state(), "an unknown slot has no box: the hub keeps its time fallback"
    m._box_cache.clear()


def test_a_car_that_leaves_takes_its_drive_through_and_stop_and_go_with_it_but_the_debt_stays():
    rc = live_rc.RaceControl({"session_type": 3})
    rc.add_penalty(4, 3); rc.add_penalty(5, 3)
    rc.dt_open[("s", "x", "g4", 1)] = (4, rc.clock.time()); rc.flag_dt_open[("s", "x", "g4", "blue", 1)] = (4, rc.clock.time()); rc.dt_open[("s", "x", "g5", 1)] = (5, rc.clock.time())
    rc.add_stopgo(4, 10)
    served_before = (set(live_rc._flag_served), set(live_rc._cut_served))
    rc.drop_red(4)   # the connection closed
    assert [p["car_id"] for p in rc.penalties] == [5]
    assert [c for c, _ in rc.dt_open.values()] == [5] and not rc.flag_dt_open and 4 not in rc.stopgos
    assert (set(live_rc._flag_served), set(live_rc._cut_served)) == served_before, "what he owed is NOT marked served: it stays due and is charged as time"
    t = rc.clock.time()
    rc.report_pit(4, True, now=t + 5, kmh=60.0); rc.report_pit(4, False, now=t + 15)   # the next driver of slot 4 passes through the pits
    assert (set(live_rc._flag_served), set(live_rc._cut_served)) == served_before, "and his pit pass serves nothing of the one before"


def test_a_truncated_server_log_is_read_again_from_its_start(tmp_path):
    from app import supervisor
    inst = supervisor.Instance.__new__(supervisor.Instance)
    log = tmp_path / "server.log"
    log.write_text("one\ntwo\nthree\n")
    inst.cwd, inst._log_pos, inst._live_from, inst._log_ino = tmp_path, 14, 14, 0
    inst.log, inst.server_id = [], 0
    log.write_text("new\n")   # the acServer restarted and wrote a shorter file
    try:
        inst._tail()
    except AttributeError:
        pass   # (collaborators that a bare instance lacks: only the position matters here)
    assert inst._log_pos == 4


def test_the_listing_times_of_penalties_do_not_outlive_the_penalties():
    from app.live.racecontrol import RaceControl
    rc = RaceControl({"session_type": 3})
    a, b, c = rc.add_penalty(1, 1), rc.add_penalty(2, 1), rc.add_penalty(3, 1)
    rc.clear_penalty(a["id"])
    rc.drop_red(2)
    rc.report_pit(3, True, now=rc.clock.time() + 5)
    rc.report_pit(3, False, now=rc.clock.time() + 9)
    assert not rc.penalties and not rc._pen_at


def test_a_new_server_log_longer_than_the_old_position_is_read_from_its_start(tmp_path):
    from app import supervisor
    inst = supervisor.Instance.__new__(supervisor.Instance)
    log = tmp_path / "server.log"
    log.write_text("one\n")
    inst.cwd, inst._log_pos, inst._live_from, inst._log_ino = tmp_path, 4, 4, 0
    inst.log, inst.server_id = [], 0
    try:
        inst._tail()   # (first look: it learns the inode)
    except AttributeError:
        pass
    log.unlink()
    log.write_text("a much longer new log\nwith two lines\n")   # a new file under the same name, already past the old position
    try:
        inst._tail()
    except AttributeError:
        pass
    assert inst.log[:1] == ["a much longer new log"], "read from the first line of the new file, not from the middle of it"


def test_the_next_driver_of_a_slot_does_not_inherit_a_silent_hub():
    rc = live_rc.RaceControl({"session_type": 3})
    rc.vsc_start = 100.0
    rc.hub_alive(4, 50.0)
    assert rc.hub_blind(4, 130.0)
    rc.drop_red(4)   # the driver of slot 4 left
    assert not rc.hub_blind(4, 130.0), "a new driver of the slot is judged like a car whose hub was never heard"
