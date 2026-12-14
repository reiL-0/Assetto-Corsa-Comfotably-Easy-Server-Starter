"""Who is at the wheel of a SHARED car: acServer says the first Steam ID of the car's list whoever sits in it (measured in tests/test_endurance_sim.py), so the driver's own script says it
in the chat («HLHWHO:<steam id>:<name>»); the manager takes it only from the car it was stamped with and only for a Steam ID of that car's list."""
import asyncio

from app import endurance
from app.config import settings
from app.live import acsp

A, B, C = "76561198000000011", "76561198000000012", "76561198000000013"


def client_with_shared_car():
    sent = []
    cl = acsp.ACSPClient(9)
    cl.send = sent.append
    cl.board.slot_guids = {0: (A, B)}
    cl.board.shared = frozenset({0})
    return cl, sent


def connect(cl, car_id=0, guid=A, name="Entry", answer=False):
    ev = {"type": "new_connection", "car_id": car_id, "driver_guid": guid, "driver_name": name, "car_model": "m", "car_skin": ""}
    if answer:
        ev["answer"] = True
    cl._apply(ev)
    cl.cars[car_id] = ev


def who(cl, text, car_id=0):
    cl._who_last.clear()
    cl.datagram_received(bytes([acsp.CHAT, car_id]) + acsp._write_string(text), ("127.0.0.1", 0))


def stints(cl, car_id=0):
    return [(s["guid"], s["name"], s["verified"], s["end"] is None) for d in cl.board.drivers if d.car_id == car_id for s in d.stints]


def test_the_script_names_the_driver_and_a_sweep_does_not_undo_it():
    cl, sent = client_with_shared_car()
    connect(cl)   # acServer: the first Steam ID, the entry's name
    assert stints(cl) == [(A, "Entry", False, True)], "provisional until his script speaks"
    who(cl, f"HLHWHO:{B}:Beto")
    assert stints(cl) == [(B, "Beto", True, True)], "the provisional stint becomes his, from the same start"
    assert len(sent) == 1 and sent[0][0] == acsp.SEND_CHAT and sent[0][1] == 0 and f"HLHWHOOK:{B}".encode("utf-32-le") in sent[0]
    cl._apply({"type": "car_info", "car_id": 0, "is_connected": True, "driver_guid": A, "driver_name": "Entry", "car_model": "m", "car_skin": ""})   # the 10 s sweep: acServer says the first one again
    assert stints(cl) == [(B, "Beto", True, True)]
    assert cl.cars[0]["driver_guid"] == B and cl.cars[0]["driver_name"] == "Beto"


def test_a_swap_opens_a_new_provisional_stint_and_the_claim_confirms_it():
    cl, _ = client_with_shared_car()
    connect(cl); who(cl, f"HLHWHO:{A}:Ana")
    cl._apply({"type": "connection_closed", "car_id": 0})
    connect(cl)   # the second driver: acServer says A again
    assert stints(cl) == [(A, "Ana", True, False), (A, "Entry", False, True)]
    cl.datagram_received(bytes([acsp.CHAT, 0]) + acsp._write_string(f"HLHWHO:{B}:Beto"), ("127.0.0.1", 0))   # at once: the pause is per connection, not per car
    assert stints(cl) == [(A, "Ana", True, False), (B, "Beto", True, True)]
    rep = endurance.report(cl.board, None, 1e12)[0]
    assert [(r["guid"], r["verified"]) for r in rep["runs"]] == [(A, True), (B, True)]


def test_what_a_script_may_not_say():
    cl, sent = client_with_shared_car()
    connect(cl); who(cl, f"HLHWHO:{A}:Ana")
    n = len(sent)
    cl.datagram_received(bytes([acsp.CHAT, 0]) + acsp._write_string(f"HLHWHO:{A}:Ana"), ("127.0.0.1", 0))   # again at once: rate limit (the ACK is not repeated)
    assert len(sent) == n
    who(cl, f"HLHWHO:{B}:Beto")   # another script claiming a car that a verified driver holds
    who(cl, f"HLHWHO:{C}:Carla")   # a Steam ID that is not of this car
    who(cl, "HLHWHO:123:Short"); who(cl, "HLHWHO:7656119800000001x:Bad"); who(cl, "HLHWHO:")
    connect(cl, car_id=1, guid=C, name="Own")
    who(cl, f"HLHWHO:{A}:Ana", car_id=1)   # a car that is not shared
    assert len(sent) == n and stints(cl) == [(A, "Ana", True, True)]
    who(cl, f"HLHWHO:{A}:" + "x\"\\\x07" * 40)   # the name: printable, no quotes or backslashes, 32 characters
    assert [d.name for d in cl.board.drivers if d.car_id == 0] == ["x" * 32]


def test_the_overall_ceiling_of_whos():
    cl, sent = client_with_shared_car()
    connect(cl); cl._who_times = [__import__("time").monotonic()] * cl.WHO_MAX
    who(cl, f"HLHWHO:{A}:Ana")
    assert stints(cl) == [(A, "Entry", False, True)] and sent == []


def test_the_automatic_token_goes_to_the_verified_driver_of_a_shared_car_only(monkeypatch):
    posted, sent = [], []
    monkeypatch.setattr(acsp, "_claim_post", lambda guid, code: posted.append(guid) or True)
    monkeypatch.setattr(settings, "csp_claim_servers", "*"); monkeypatch.setattr(settings, "claim_secret", "s3cret")
    cl, sent = client_with_shared_car()

    def hello():
        async def go():
            cl._claim_last.clear()
            cl.datagram_received(bytes([acsp.CHAT, 0]) + acsp._write_string("\t\t\t\t$OPRHELLO"), ("127.0.0.1", 0))
            await asyncio.gather(*list(cl._claim_tasks))
        asyncio.run(go())
    connect(cl); hello()
    assert posted == [], "nobody has said who he is: no token for the first Steam ID of the list"
    who(cl, f"HLHWHO:{B}:Beto"); hello()
    assert posted == [B]

    async def swapped():   # the car changes hands while the website is answering
        cl._claim_last.clear()
        cl.datagram_received(bytes([acsp.CHAT, 0]) + acsp._write_string("\t\t\t\t$OPRHELLO"), ("127.0.0.1", 0))
        cl._apply({"type": "connection_closed", "car_id": 0})
        connect(cl); who(cl, f"HLHWHO:{B}:Beto")   # (the same Steam ID back in: still another connection)
        await asyncio.gather(*list(cl._claim_tasks))
    n = len(sent)
    asyncio.run(swapped())
    assert not any(f"OPRCLAIM".encode("utf-32-le") in p for p in sent[n:]), "a code made for one connection is not delivered to the next"


def test_a_driver_nobody_identified_is_told_the_hub_is_missing_once():
    cl, _ = client_with_shared_car()
    connect(cl)
    told = set()
    assert endurance.unverified(cl.board, cl.board.drivers[0].stints[0]["start"] + 30, told) == []
    got = endurance.unverified(cl.board, cl.board.drivers[0].stints[0]["start"] + 61, told)
    assert [c for c, _ in got] == [0] and endurance.unverified(cl.board, 1e12, told) == []
    who(cl, f"HLHWHO:{A}:Ana")
    assert endurance.unverified(cl.board, 1e12, set()) == [], "a verified driver is never told"


def test_the_pit_reminder_is_a_banner_of_that_car_and_chat_only_without_a_hub():
    from app.live import racecontrol as rcl
    cl, sent = client_with_shared_car()
    cl.session = {"type": "new_session"}
    cl.board.session = cl.session
    connect(cl)
    cl._pit_notice(0, endurance.SAY["over"])
    rc = rcl.state_of(cl.server_id, True, cl.session)
    assert [(n["text"], n["to"]) for n in rc.notices] == [(endurance.SAY["over"], 0)]
    assert len(sent) == 1, "no HLHWHO heard: the chat too"
    who(cl, f"HLHWHO:{A}:Ana"); n = len(sent)
    cl._pit_notice(0, endurance.SAY["over"])
    assert len(sent) == n, "the hub draws it"


def test_the_car_state_goes_to_the_next_driver_once_and_only_from_who_was_handed_it():
    cl, sent = client_with_shared_car()
    good = "31.5:0,12,0,0:870:41,41,38,38"
    connect(cl); who(cl, f"HLHWHO:{A}:Ana")
    cl._state(0, good)
    assert cl._car_state == {0: good}
    for bad in ("999:0,0,0,0:1000:0,0,0,0", "nan:0,0,0,0:1:0,0,0,0", "1:0,0,0:1:0,0,0,0", "x", "1:0,0,0,0:1"):
        cl._state_last.clear(); cl._state(0, bad)
    assert cl._car_state == {0: good}
    cl._apply({"type": "connection_closed", "car_id": 0, "driver_guid": str(A), "driver_name": "Ana", "car_model": "m", "car_skin": ""})
    connect(cl)
    cl._state_last.clear(); cl._state(0, "70:0,0,0,0:1000:0,0,0,0")
    assert cl._car_state == {0: good}, "a driver not yet handed the car cannot overwrite it with his fresh one"
    n = len(sent); who(cl, f"HLHWHO:{B}:Beto")
    assert len(sent) == n + 2 and "HLHSTATE".encode("utf-32-le") in sent[n] and "HLHWHOOK".encode("utf-32-le") in sent[n + 1]
    cl._who_last.clear(); n = len(sent); who(cl, f"HLHWHO:{B}:Beto")
    assert len(sent) == n + 1, "handed once per connection"


def test_what_the_hub_is_told_of_the_teams():
    s = {"spectator_slots": 1, "entries": [{"spectator": False}, {"spectator": True}]}
    assert endurance.hub_view(s, frozenset({0})) == {"shared": [0], "spectators": [1]}
    assert endurance.hub_view({**s, "spectator_slots": 0}, frozenset()) == {}


def test_a_shared_car_is_set_up_by_its_first_driver():
    from app import setupcheck
    setupcheck.forget_team(77)
    mine = {"WING_1": 5, "DAMP_BUMP_LF": 3, "PRESSURE_LF": 24}
    assert setupcheck.team_reference(77, 0, str(A), mine) is None
    ref = setupcheck.team_reference(77, 0, str(B), {})
    assert ref == {"DAMP_BUMP_LF": 3}
    assert setupcheck.compare(ref, {"WING_1": 9, "DAMP_BUMP_LF": 3, "PRESSURE_LF": 26}, False, None)["status"] == "ok"
    assert [d["key"] for d in setupcheck.compare(ref, {"DAMP_BUMP_LF": 8}, False, None)["diffs"]] == ["DAMP_BUMP_LF"]
    setupcheck.forget_team(77)
    assert setupcheck.team_reference(77, 0, str(B), mine) is None


def test_the_panel_says_what_a_teammate_may_change():
    from app import setupcheck
    from app.schemas.servers import SessionIn
    setupcheck.forget_team(78)
    mine = {"WING_1": 5, "DAMP_BUMP_LF": 3, "FRONT_BIAS": 60}
    setupcheck.team_reference(78, 0, str(A), mine)
    assert setupcheck.team_reference(78, 0, str(B), {}, ["dampers"]) == {"WING_1": 5}
    assert setupcheck.team_reference(78, 0, str(B), {}, []) == {"WING_1": 5, "DAMP_BUMP_LF": 3}, "nothing ticked; the cockpit stays free"
    assert set(SessionIn.model_fields["setup_free"].annotation.__args__[0].__args__[0].__args__) == set(setupcheck.TEAM_GROUPS)


def test_the_time_at_the_wheel_is_only_for_a_shared_car():
    cl, _ = client_with_shared_car()
    connect(cl); connect(cl, car_id=1, guid=B, name="Solo")
    rules, late = {"max_stint_min": 1, "warn_before_min": 1}, __import__("time").time() + 600
    assert [c for c, _t in endurance.remind(cl.board, rules, late, set())] == [0]
    for d in cl.board.drivers:
        d.stints[-1]["laps"] = [d.stints[-1]["start"] + 100.0, d.stints[-1]["start"] + 200.0]   # past the limit and past the lap of grace
    assert {c["car_id"]: bool(c["breaches"]) for c in endurance.report(cl.board, rules, late)} == {0: True, 1: False}


def test_a_team_car_is_told_the_name_the_others_must_read():
    cl, sent = client_with_shared_car()
    cl.slot_teams = {0: "Apex Racing Team"}
    connect(cl)
    who(cl, f"HLHWHO:{B}:Juan Arturo Pérez Rodríguez")
    assert "$HLHNAME:Apex Racing Team JP".encode("utf-32-le") in sent[-1] and sent[-1][1] == 0
    who(cl, f"HLHWHO:{C}:Carla")   # a refused claim is told no name
    assert len(sent) == 2


def test_a_letter_the_chat_cannot_carry_loses_its_accent():
    assert acsp._latin("Škoda Łukasz Pérez") == "Skoda ukasz Pérez"


def test_the_name_is_said_once_per_connection_though_the_script_asks_every_minute():
    cl, sent = client_with_shared_car()
    cl.slot_teams = {0: "Apex"}
    named = lambda: sum("$HLHNAME:".encode("utf-32-le") in p for p in sent)
    connect(cl)
    for _ in range(3):
        who(cl, f"HLHWHO:{B}:Beto Ruiz")
    assert named() == 1
    cl._apply({"type": "connection_closed", "car_id": 0})
    connect(cl); who(cl, f"HLHWHO:{B}:Beto Ruiz")   # back in: his game forgot it
    assert named() == 2


def test_swap_fresh_hands_another_driver_a_new_car_and_his_own_back_as_he_left_it():
    cl, sent = client_with_shared_car()
    cl.endurance_rules = {"swap_fresh": True}
    handed = lambda: sum("HLHSTATE".encode("utf-32-le") in p for p in sent)

    def get_in(guid, name):
        cl._apply({"type": "connection_closed", "car_id": 0, "driver_guid": A, "driver_name": "x", "car_model": "m", "car_skin": ""})
        connect(cl)
        who(cl, f"HLHWHO:{guid}:{name}")

    connect(cl); who(cl, f"HLHWHO:{A}:Ana")
    cl._state(0, "31.5:0,12,0,0:870:41,41,38,38")
    get_in(A, "Ana")
    assert handed() == 1, "the same driver reconnecting gets no free repair"
    get_in(B, "Beto")
    assert handed() == 1, "another driver: a new car"
    get_in(A, "Ana")   # Beto left without reporting anything: what Ana left before him is gone
    assert handed() == 1


def test_a_spectator_slot_is_no_team_car_for_the_stint_rules_the_reminders_or_the_hub_chat():
    """Casters share one GUID list like a team (board.shared), but they drive nothing: no pit reminder, no «hub missing» chat, no min_drive / min_swaps breach in the final report."""
    rules = {"max_stint_min": 10, "warn_before_min": 5, "min_drive_min": 5, "min_swaps": 1, "spectator_cars": [1]}
    cl, _ = client_with_shared_car()
    cl.board.slot_guids = {0: (A, B), 1: (B, C)}
    cl.board.shared = frozenset({0, 1})
    cl.board.session = {"session_type": 3, "laps": 0, "time_min": 120}
    connect(cl, 0, A, "Ana")
    connect(cl, 1, C, "Caster")
    t0 = cl.board.drivers[0].stints[0]["start"]
    late = t0 + 11 * 60
    assert {c for c, _ in endurance.remind(cl.board, rules, late, set())} == {0}, "only the racing team car is reminded"
    assert {c for c, _ in endurance.unverified(cl.board, t0 + 120, set(), rules)} == {0}
    cars = {c["car_id"]: c for c in endurance.report(cl.board, rules, late, True, {0: [A, B], 1: [B, C]})}
    assert cars[1]["breaches"] == [] and all(b["kind"] in ("min_drive", "min_swaps", "max_stint") for b in cars[0]["breaches"]) and cars[0]["breaches"]


def test_the_final_endurance_report_is_written_beside_the_race_result_before_the_next_session_wipes_it(tmp_path):
    import json
    rules = {"max_stint_min": 10, "warn_before_min": 5, "min_drive_min": 0, "min_swaps": 1, "spectator_cars": []}
    cl, _ = client_with_shared_car()
    cl.board.session = {"session_type": 3, "laps": 0, "time_min": 30}
    connect(cl, 0, A, "Ana")
    endurance.file(9, "2026_12_14_10_0_RACE.json", cl.board, rules, tmp_path, cl.board.drivers[0].stints[0]["start"] + 60)
    saved = json.loads((tmp_path / "2026_12_14_10_0_RACE.endurance").read_text())
    assert saved["cars"][0]["car_id"] == 0 and saved["cars"][0]["breaches"], "a car with one run and min_swaps 1 is short"
    endurance.file(9, "2026_12_14_9_0_QUALIFY.json", cl.board, rules, tmp_path, 0)
    assert [p.name for p in tmp_path.iterdir()] == ["2026_12_14_10_0_RACE.endurance"], "only races"
