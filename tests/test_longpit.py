"""Endurance long pit (app/longpit.py)."""
from types import SimpleNamespace

from app import longpit


def _client(rule=60, session=3):
    return SimpleNamespace(endurance_rules={"long_pit_s": rule}, session={"session_type": session}, session_t0=100.0, board=SimpleNamespace(shared={0}, slot_guids={0: ("a", "b")}), long_pit={}, server_id=1, cars={})


def ev(c, t, now, car=0, **kw):
    longpit.on_event(c, {"type": t, "car_id": car, **kw}, now)


def move(c, now, x, kmh):
    ev(c, "car_update", now, pos=(x, 0.0, 1.0), velocity=(kmh / 3.6, 0.0, 0.0))


def test_the_next_driver_is_held_what_is_left_of_the_time():
    c = _client()
    ev(c, "connection_closed", 200.0)
    assert longpit.view(c, 201.0) is None, "nobody in the car yet"
    ev(c, "new_connection", 225.0)
    assert longpit.view(c, 230.0) == {"stage": 8, "cars": [0], "left": [30]}
    ev(c, "connection_closed", 231.0)
    ev(c, "new_connection", 240.0)
    assert longpit.view(c, 240.0)["left"] == [20], "leaving again does not restart the count"
    assert longpit.view(c, 261.0) is None


def test_only_a_race_after_the_lights_a_shared_car_and_with_the_rule():
    for c, now, car in ((_client(rule=0), 200.0, 0), (_client(session=1), 200.0, 0), (_client(), 50.0, 0), (_client(), 200.0, 1)):
        ev(c, "connection_closed", now, car)
        ev(c, "new_connection", now + 1, car)
        assert longpit.view(c, now + 2) is None


def test_a_late_swap_is_not_held():
    c = _client()
    ev(c, "connection_closed", 200.0)
    ev(c, "new_connection", 261.0)
    assert longpit.view(c, 261.0) is None


def test_driving_off_the_box_early_is_one_sanction_and_a_teleport_back_is_none(monkeypatch):
    done = []
    monkeypatch.setattr(longpit, "_sanction", lambda client, car, left, now: done.append((car, left)) or len(done) > 1)   # (the first try cannot be written down)
    c = _client()
    ev(c, "connection_closed", 200.0)
    ev(c, "new_connection", 210.0)
    move(c, 211.0, 5.0, 0)        # appears in its box
    move(c, 212.0, 400.0, 0)      # a jump while standing
    move(c, 213.0, 400.0, 50)     # one packet is not enough
    move(c, 214.0, 5.0, 0)
    assert not done
    for i in range(4):
        move(c, 220.0 + i, 40.0 + i * 10, 60)
    move(c, 224.0, 80.0, 0)
    move(c, 225.0, 90.0, 60); move(c, 226.0, 100.0, 60)
    assert done == [(0, 39), (0, 38)], "tried until it is written, then never again"


def test_the_sanction_goes_to_the_flag_ledger():
    from app.stewards.auto import FLAG_REASONS
    assert "long_pit" in FLAG_REASONS


def test_casters_and_the_pace_car_are_left_alone(monkeypatch):
    from app import endurance, gridtimes
    session = {"spectator_slots": 1, "endurance": {"long_pit_s": 60}, "entries": [{"spectator": True}, {}]}
    assert endurance.rules_of(session)["spectator_cars"] == [0]
    c = _client()
    c.endurance_rules = endurance.rules_of(session)
    ev(c, "connection_closed", 200.0)
    ev(c, "new_connection", 210.0)
    assert longpit.view(c, 211.0) is None, "a caster's slot is shared too, but nobody swaps there"
    c = _client()
    monkeypatch.setattr(gridtimes, "pace_guid", lambda sid: "b")
    ev(c, "connection_closed", 200.0)
    ev(c, "new_connection", 210.0)
    assert longpit.view(c, 211.0) is None, "the pace car"
