"""F1 start with grid boxes: each car's box is where it stood while the race waited for its lights; after the formation lap a car standing further than BOX_TOL_M from its box gets
GRID_BOX_PENALTY_S on the result (a FlagDue of kind `grid`, kept across the restart), the cars in their boxes are held (pit_hold), and the race is restarted so the start is acServer's own."""
import time
from types import SimpleNamespace

from app import racecontrol as adapter
from app.live import acsp, racecontrol as live_rc
from test_racecontrol import live  # noqa: F401  (fixture)

G3, G4 = "76561190000000001", "76561190000000004"


def _wait_for_lights(client):
    client.session = {"session_index": 0, "session_type": 3}
    client.session_t0 = time.time() + 60   # (the lights are a minute away: the race is waiting)


def test_the_box_is_where_the_car_stood_still_before_the_lights(live):
    sid, client, _ = live
    _wait_for_lights(client)
    client.cars[4] = {"driver_guid": G4}
    client._learn_grid_box({"car_id": 3, "velocity": [0.0, 0.0, 0.0], "pos": [10.0, 0.0, 20.0]})
    client._learn_grid_box({"car_id": 4, "velocity": [5.0, 0.0, 0.0], "pos": [30.0, 0.0, 40.0]})   # (moving: not a box)
    assert client.grid_boxes == {G3: (10.0, 0.0, 20.0)}
    client.session_t0 = time.time() - 1   # the lights are out: nothing more is learnt
    client._learn_grid_box({"car_id": 3, "velocity": [0.0, 0.0, 0.0], "pos": [99.0, 0.0, 99.0]})
    assert client.grid_boxes == {G3: (10.0, 0.0, 20.0)}


def _formed(live, monkeypatch):
    sid, client, sent = live
    from app import timeline
    from app.stewards import engine
    monkeypatch.setattr(client, "_record", lambda e: None)
    monkeypatch.setattr(engine, "on_event", lambda *args: None)
    monkeypatch.setattr(timeline, "on_session_event", lambda *args: None)
    _wait_for_lights(client)
    client.cars[4] = {"driver_name": "Bea", "driver_guid": G4}
    client.grid_boxes = {G3: (0.0, 0.0, 0.0), G4: (0.0, 0.0, -8.0)}
    rc = live_rc.state_of(sid, True, client.session, create=True)
    rc.audit_guids = {3: G3, 4: G4}
    live_rc.FORMATION_MODE[sid] = "f1"
    t = [100.0]
    monkeypatch.setattr(rc.clock, "monotonic", lambda: t[0])
    inst = SimpleNamespace(server_id=sid, acsp=client)
    return sid, client, sent, rc, t, inst


def test_an_f1_start_needs_no_pace_car_judges_each_box_holds_the_cars_in_theirs_and_restarts_the_race(live, monkeypatch):
    sid, client, sent, rc, t, inst = _formed(live, monkeypatch)
    S = lambda p: SimpleNamespace(progress=p)
    try:
        assert rc.pace_car is None and adapter.rolling_start(rc, client.cars) is True and rc.formation and rc.flag == "yellow", "the pole sitter leads: no pace car needed"
        assert rc.formation_tick({3: S(0.8), 4: S(0.78)}, {3: 80.0, 4: 80.0}) == [("regroup",)]
        client.cars[3].update(pos=[0.4, 0.0, 0.3])    # in its box
        client.cars[4].update(pos=[0.0, 0.0, -11.0])  # 3 m behind its box
        adapter.grid_boxes(inst, rc, {3: 0.0, 4: 0.0})
        assert rc.grid_restart and rc.grid_held == {3}, "the car in its box is held, the one out of it is not"
        assert adapter._pit_hold(sid, inst) == {"stage": 0, "cars": [3]}, "the hub brakes it through pit_hold"
        assert adapter._grid_box(sid, inst) == {"3": [0.0, 0.0, 0.0], "4": [0.0, 0.0, -8.0]}, "every hub gets the boxes and draws only its own"
        assert rc.formation_tick({3: S(0.98), 4: S(0.97)}, {3: 0.0, 4: 0.0}) == []
        t[0] += 2.5
        acts = rc.formation_tick({3: S(0.98), 4: S(0.97)}, {3: 0.0, 4: 0.0})
        assert acts == [("restart", [3, 4])], acts
        adapter.grid_restart(inst, rc, acts[0][1])
        assert adapter._grid_box(sid, inst) is None, "after the start nobody sees a box"
        assert sent == [acsp.encode_restart_session()] and client.grid_restart_pending and client.grid_restart_pending[0] == 0 and not rc.formation and not rc.grid_held
        dues = [d for d in live_rc.pending_flag_dues() if d["server_id"] == sid and d["kind"] == "grid"]
        assert [(d["driver_guid"], d["seconds"]) for d in dues] == [(G4, live_rc.GRID_BOX_PENALTY_S)], "only the car out of its box pays, once"
        assert any(n["text"].startswith("PENALIZACIÓN: fuera de tu cajón") and n["to"] == 4 for n in rc.snapshot()["notices"])
        adapter.grid_restart(inst, rc, [3, 4])
        assert len(sent) == 1, "the restart is sent once"
        client._apply({"type": "new_session", "session_index": 0, "session_type": 3, "elapsed_ms": -60000})   # acServer's own start
        rc2 = live_rc.state_of(sid, True, client.session)
        assert not client.grid_restart_pending and client.grid_boxes and not (rc2 and rc2.formation), "the restart is the real start: no second formation, the boxes are kept"
    finally:
        live_rc.FORMATION_MODE.pop(sid, None)
        live_rc.acknowledge_flag([d for d in live_rc.pending_flag_dues() if d["server_id"] == sid], set())


def test_without_boxes_the_f1_start_keeps_its_own_green(live, monkeypatch):
    sid, client, sent, rc, t, inst = _formed(live, monkeypatch)
    client.grid_boxes = {}
    S = lambda p: SimpleNamespace(progress=p)
    try:
        adapter.rolling_start(rc, client.cars)
        rc.formation_tick({3: S(0.8)}, {3: 80.0})
        adapter.grid_boxes(inst, rc, {3: 0.0})
        assert not rc.grid_restart
        rc.formation_tick({3: S(0.98)}, {3: 0.0})
        t[0] += 2.5
        rc.formation_tick({3: S(0.98)}, {3: 0.0})
        assert rc._f1["phase"] == "count" and sent == [], "no boxes known: the green after the count, no restart"
    finally:
        live_rc.FORMATION_MODE.pop(sid, None)


def test_a_lost_restart_never_claims_a_later_session(live, monkeypatch):
    sid, client, sent, rc, t, inst = _formed(live, monkeypatch)
    try:
        client.grid_restart_pending = (0, time.time() - 1)   # (the restart was sent and its NEW_SESSION never came in time)
        client._apply({"type": "new_session", "session_index": 0, "session_type": 3, "elapsed_ms": -60000})
        assert client.grid_restart_pending is None and client.grid_boxes == {}, "a late NEW_SESSION is a new race: the old boxes go"
        client.grid_restart_pending = (0, time.time() + 20)
        client._apply({"type": "new_session", "session_index": 1, "session_type": 3, "elapsed_ms": -60000})
        assert client.grid_restart_pending is None, "another session index is not our restart"
    finally:
        live_rc.FORMATION_MODE.pop(sid, None)
