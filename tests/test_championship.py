import json
from pathlib import Path

from conftest import ADMIN
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app

client = TestClient(app, headers=ADMIN)


def _write_race_result(server_id: int, filename: str, results: list[dict]) -> None:
    d = Path(settings.data_dir) / "instances" / str(server_id) / "results"
    d.mkdir(parents=True, exist_ok=True)
    (d / filename).write_text(json.dumps({"Type": "Race", "TrackName": "spa", "Result": results, "Laps": []}))


def test_non_racing_director_does_not_occupy_places_or_take_points():
    sid = client.post("/api/v1/servers", json={"name": "Non-racing"}).json()["id"]
    _write_race_result(sid, "race.json", [
        {"DriverName": "Ann", "DriverGuid": "76561190000000001", "TotalTime": 100},
        {"DriverName": "Director", "DriverGuid": "76561190000000009", "TotalTime": 101},
        {"DriverName": "Bob", "DriverGuid": "76561190000000002", "TotalTime": 102},
    ])
    cid = client.post("/api/v1/championships", json={"name": "Director test"}).json()["id"]
    assert client.post(f"/api/v1/championships/{cid}/members", json={
        "guid": "76561190000000009", "name": "Director", "non_racing": True}).status_code == 200
    assert client.post(f"/api/v1/championships/{cid}/events", json={"server_id": sid, "filename": "race.json"}).status_code == 201
    race = client.get(f"/api/v1/championships/{cid}/races").json()[0]
    assert [(r["driver_name"], r["position"], r["points"]) for r in race["classification"]] == [
        ("Ann", 1, 25), ("Bob", 2, 18)]
    assert {r["driver_name"]: r["points"] for r in client.get(f"/api/v1/championships/{cid}/standings").json()} == {
        "Ann": 25, "Bob": 18}


def test_championship_standings_across_two_races():
    sid = client.post("/api/v1/servers", json={"name": "ChampServer"}).json()["id"]

    _write_race_result(
        sid,
        "race1.json",
        [
            {"DriverName": "Alice", "DriverGuid": "1", "TotalTime": 600000},
            {"DriverName": "Bob", "DriverGuid": "2", "TotalTime": 605000},
        ],
    )
    _write_race_result(
        sid,
        "race2.json",
        [
            {"DriverName": "Bob", "DriverGuid": "2", "TotalTime": 600000},
            {"DriverName": "Alice", "DriverGuid": "1", "TotalTime": 605000},
        ],
    )

    champ = client.post("/api/v1/championships", json={"name": "OPRL GT3 Cup"}).json()
    cid = champ["id"]
    assert champ["points_system"][0] == 25

    for fname in ("race1.json", "race2.json"):
        r = client.post(f"/api/v1/championships/{cid}/events", json={"server_id": sid, "filename": fname})
        assert r.status_code == 201, r.text

    assert len(client.get(f"/api/v1/championships/{cid}/events").json()) == 2

    standings = client.get(f"/api/v1/championships/{cid}/standings").json()
    assert standings[0]["driver_guid"] in ("1", "2")
    assert standings[0]["points"] == 43  # 25 + 18, tied on points but ranked by wins
    assert standings[0]["wins"] == 1
    assert standings[1]["points"] == 43
    assert {s["driver_guid"] for s in standings} == {"1", "2"}

    assert client.delete(f"/api/v1/championships/{cid}").status_code == 204
    assert client.get(f"/api/v1/championships/{cid}").status_code == 404


def test_add_event_requires_existing_result_file():
    sid = client.post("/api/v1/servers", json={"name": "NoResults"}).json()["id"]
    cid = client.post("/api/v1/championships", json={"name": "Empty Cup"}).json()["id"]
    r = client.post(f"/api/v1/championships/{cid}/events", json={"server_id": sid, "filename": "missing.json"})
    assert r.status_code == 404


def test_edit_points_system_and_remove_a_counted_race():
    sid = client.post("/api/v1/servers", json={"name": "ChampEdit"}).json()["id"]
    _write_race_result(sid, "r.json", [{"DriverName": "Al", "DriverGuid": "7", "TotalTime": 1}])
    cid = client.post("/api/v1/championships", json={"name": "C"}).json()["id"]
    ev = client.post(f"/api/v1/championships/{cid}/events", json={"server_id": sid, "filename": "r.json"}).json()

    r = client.patch(f"/api/v1/championships/{cid}", json={"name": "C2", "points_system": [50, 30]})
    assert r.status_code == 200 and r.json()["name"] == "C2"
    assert client.get(f"/api/v1/championships/{cid}/standings").json()[0]["points"] == 50   # new table applies on read

    assert client.delete(f"/api/v1/championships/{cid}/events/{ev['id']}").status_code == 204
    assert client.get(f"/api/v1/championships/{cid}/standings").json() == []
    assert client.delete(f"/api/v1/championships/{cid}/events/{ev['id']}").status_code == 404
    assert client.patch("/api/v1/championships/9999", json={"name": "x"}).status_code == 404



def test_league_roster_practice_requirement_and_locked_entry_list(monkeypatch):
    import time
    from sqlmodel import Session
    from app import discord
    from app.db import engine
    from app.league import session_for
    from app.models import Activity, Event
    from conftest import ADMIN
    from fastapi.testclient import TestClient
    from app.main import app
    api = TestClient(app, headers=ADMIN)
    A, B = "76561198000000001", "76561198000000002"
    lg = api.post("/api/v1/championships", json={"name": "Liga GT", "practice_required": True, "practice_laps": 2, "practice_days": 7,
                                                 "penalties": [{"name": "Contacto", "seconds": 5}, {"name": "Falta grave", "dsq": True}]}).json()
    assert api.patch(f"/api/v1/championships/{lg['id']}", json={"name": "Liga GT", "points_system": [10, 5]}).json()["practice_laps"] == 2   # rules not sent are kept
    for g, n in ((A, "Ana"), (B, "Beto")):
        assert api.post(f"/api/v1/championships/{lg['id']}/members", json={"guid": g, "name": n, "car": "bmw"}).status_code == 200
    now = time.time()
    with Session(engine) as s:   # Ana: 2 valid laps + 1 cut; Beto: 1 valid + 3 that do not count (cut, old, unknown)
        for g, cuts, age in ((A, 0, 60), (A, 0, 120), (A, 2, 30), (B, 0, 90), (B, 1, 90), (B, 0, 9 * 86400), (B, None, 90)):
            s.add(Activity(ts=now - age, server_id=1, kind="lap", guid=g, value=90000, cuts=cuts))
        ev = Event(title="Ronda 1", data={"name": "r1", "track": "spa", "cars": ["bmw", "audi"]}, league_id=lg["id"])
        s.add(ev)
        s.commit()
        said = []
        monkeypatch.setattr(discord, "alert", said.append)
        out = session_for(s, ev, now)
        assert [e.guid for e in out.entries] == [A] and out.locked and not out.pickup and out.entries[0].model == "bmw"
        assert said and "Beto (1/2)" in said[0]
        api.post(f"/api/v1/championships/{lg['id']}/members", json={"guid": B, "name": "Beto", "exempt": True})
        assert sorted(e.guid for e in session_for(s, ev, now).entries) == [A, B]   # an exempt driver is let in
        api.patch(f"/api/v1/championships/{lg['id']}", json={"name": "Liga GT", "practice_required": False})
        api.post(f"/api/v1/championships/{lg['id']}/members", json={"guid": B, "name": "Beto"})
        assert len(session_for(s, ev, now).entries) == 2                           # the checkbox off: everybody


def test_a_league_events_race_result_is_counted_by_its_schedule(monkeypatch):
    import json, os, time
    from pathlib import Path
    from sqlmodel import Session, select
    from app import league
    from app.config import settings
    from app.db import engine
    from app.models import ChampionshipEvent, Event, Schedule
    from conftest import ADMIN
    from fastapi.testclient import TestClient
    from app.main import app
    api = TestClient(app, headers=ADMIN)
    sid = api.post("/api/v1/servers", json={"name": "Cuenta"}).json()["id"]
    lg = api.post("/api/v1/championships", json={"name": "Liga cuenta"}).json()
    d = Path(settings.data_dir) / "instances" / str(sid) / "results"
    d.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for name, kind, age in (("race.json", "Race", 60), ("quali.json", "Qualify", 60), ("old.json", "Race", 7200)):
        (d / name).write_text(json.dumps({"Type": kind, "TrackName": "spa", "Result": [], "Laps": []}))
        os.utime(d / name, (now - age, now - age))
    with Session(engine) as s:
        ev = Event(title="R1", data={"name": "r", "track": "spa", "cars": ["a"]}, league_id=lg["id"])
        s.add(ev)
        s.commit()
        sc = Schedule(event_id=ev.id, server_id=sid, start_at=now - 1800, state="running")
        s.add(sc)
        s.commit()
        assert league.count_results(s, sc, ev, now + 60) == 1 and league.count_results(s, sc, ev, now + 60) == 0   # only the race inside the window, once
        rows = {r.filename: r for r in s.exec(select(ChampionshipEvent).where(ChampionshipEvent.championship_id == lg["id"])).all()}
        assert set(rows) == {"race.json", "quali.json"} and rows["race.json"].event_id == ev.id   # the old race is outside the window
        assert (rows["race.json"].session_type, rows["quali.json"].session_type) == ("Race", "Qualify")


def _qualy_result(sid, name, order):
    """A qualifying result with `order` (Steam IDs, best first); written now."""
    import json
    from pathlib import Path
    from app.config import settings
    d = Path(settings.data_dir) / "instances" / str(sid) / "results"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(json.dumps({"Type": "Qualify", "TrackName": "spa", "Result": [
        {"DriverName": g[-2:], "DriverGuid": g, "CarModel": "bmw", "BestLap": 90000 + i, "TotalTime": 0} for i, g in enumerate(order)], "Laps": []}))


def test_league_suspensions_kinds_grid_places_and_non_racing_cars(monkeypatch):
    import time
    from sqlmodel import Session, select
    from app import discord, league
    from app.db import engine
    from app.models import Event, LeagueSuspension, Penalty, Schedule
    from app.results import apply_penalties, parse_result_file
    from conftest import ADMIN
    from fastapi.testclient import TestClient
    from app.main import app
    monkeypatch.setattr(discord, "announce", lambda t: None)
    monkeypatch.setattr(discord, "alert", lambda t: None)
    api = TestClient(app, headers=ADMIN)
    G = [f"7656119800000010{i}" for i in range(6)]   # 0 = safety car, 1..5 drivers
    lg = api.post("/api/v1/championships", json={"name": "Liga susp"}).json()
    base = f"/api/v1/championships/{lg['id']}"
    for i, g in enumerate(G):
        assert api.post(base + "/members", json={"guid": g, "name": f"P{i}", "non_racing": i == 0}).status_code == 200
    sus = base + "/suspensions"
    assert api.post(sus, json={"guid": G[0], "kind": "ban", "reason": "no corre"}).status_code == 422          # a non-racing car is never suspended
    assert api.post(sus, json={"guid": G[1], "kind": "time", "reason": "falta días"}).status_code == 422      # needs its amount
    assert api.post(sus, json={"guid": G[1], "kind": "time", "days": 2, "reason": "Choque grave"}).status_code == 201
    assert api.post(sus, json={"guid": G[2], "kind": "races", "races": 2, "reason": "Reincidente"}).status_code == 201
    assert api.post(sus, json={"guid": G[3], "kind": "ban", "reason": "Conducta"}).status_code == 201
    assert api.post(sus, json={"guid": G[4], "kind": "grid", "places": 20, "reason": "Frenó en pista"}).status_code == 201
    # entry list: the three suspended out, the safety car (non racing) and the one with only a grid penalty in
    ev_row = Event(title="R1", data={"name": "r", "track": "spa", "cars": ["bmw"]}, league_id=lg["id"])
    sid = api.post("/api/v1/servers", json={"name": "Susp"}).json()["id"]
    with Session(engine) as s:
        s.add(ev_row)
        s.commit()
        assert sorted(e.guid for e in league.session_for(s, ev_row, time.time()).entries) == sorted([G[0], G[4], G[5]])
        # qualifying: safety car P1, then G[1], G[4] (20 places to lose), G[5] last of the racers
        _qualy_result(sid, "q1.json", [G[0], G[1], G[4], G[5]])
        sc = Schedule(event_id=ev_row.id, server_id=sid, start_at=time.time() - 600, state="running")
        s.add(sc)
        s.commit()
        league.count_results(s, sc, ev_row, time.time() + 60)
        pen = s.exec(select(Penalty).where(Penalty.filename == "q1.json")).all()
        assert [(p.driver_guid, p.kind, p.value) for p in pen] == [(G[4], "grid", 1)]   # 3 racers: only 1 place behind him; the safety car does not count
        x = s.exec(select(LeagueSuspension).where(LeagueSuspension.guid == G[4])).one()
        assert x.places_left == 19 and x.active                                          # the other 19 wait for the next qualifying
        parsed = apply_penalties(parse_result_file(__import__("app.servers", fromlist=["result_path"]).result_path(sid, "q1.json")), pen, frozenset([G[0]]))
        assert parsed["grid"] == [G[1], G[5], G[4]]                                      # without the safety car, G[4] last
        # a counted race uses up the suspensions in races: 2 -> 1
        import json, os
        from pathlib import Path
        from app.config import settings
        rf = Path(settings.data_dir) / "instances" / str(sid) / "results" / "r1.json"
        rf.write_text(json.dumps({"Type": "Race", "TrackName": "spa", "Result": [], "Laps": []}))
        league.count_results(s, sc, ev_row, time.time() + 60)
        assert s.exec(select(LeagueSuspension).where(LeagueSuspension.guid == G[2])).one().races_left == 1
    # qualifying ban: only while the league event is running and the driver has an active qualy suspension
    assert not league.qualy_banned(sid, G[5])
    assert api.post(sus, json={"guid": G[5], "kind": "qualy", "races": 1, "reason": "Antideportivo"}).status_code == 201
    assert league.qualy_banned(sid, G[5]) and not league.qualy_banned(sid, G[1])
    listed = api.get(sus).json()
    assert all(r["active"] for r in listed[:5]) and api.delete(f"{sus}/{listed[0]['id']}").status_code == 204
    assert not league.qualy_banned(sid, G[5])


def test_counting_a_race_makes_cut_notices_for_a_league_with_rules():
    import json, os, time
    from pathlib import Path
    from sqlmodel import Session, select
    from app import league
    from app.config import settings
    from app.db import engine
    from app.models import Event, Notice, Penalty, Schedule
    from conftest import ADMIN
    from fastapi.testclient import TestClient
    from app.main import app
    api = TestClient(app, headers=ADMIN)
    sid = api.post("/api/v1/servers", json={"name": "Auto"}).json()["id"]
    G = "76561190000000009"
    rules = {"cuts_per_step": 2, "step_seconds": 3, "max_seconds": 30}
    ids = [api.post("/api/v1/championships", json={"name": n, **extra}).json()["id"] for n, extra in (("Con reglas", {"auto_rules": rules}), ("Sin reglas", {}))]
    assert api.get(f"/api/v1/championships/{ids[0]}").json()["auto_rules"] == rules and api.get(f"/api/v1/championships/{ids[1]}").json()["auto_rules"] is None
    assert api.patch(f"/api/v1/championships/{ids[0]}", json={"name": "Con reglas", "auto_rules": {"cuts_per_step": 0, "step_seconds": 3, "max_seconds": 30}}).status_code == 422
    d = Path(settings.data_dir) / "instances" / str(sid) / "results"
    d.mkdir(parents=True, exist_ok=True)
    now = time.time()
    (d / "r.json").write_text(json.dumps({"Type": "Race", "TrackName": "spa", "Result": [{"DriverName": "G", "DriverGuid": G, "CarModel": "x", "BestLap": 1, "TotalTime": 100}],
                                          "Laps": [{"DriverName": "G", "DriverGuid": G, "CarId": 0, "LapTime": 90000, "Cuts": 3}]}))
    os.utime(d / "r.json", (now - 60, now - 60))
    got = []
    for lid in ids:
        with Session(engine) as s:
            ev = Event(title="R", data={"name": "r", "track": "spa", "cars": ["a"]}, league_id=lid)
            s.add(ev)
            s.commit()
            sc = Schedule(event_id=ev.id, server_id=sid, start_at=now - 1800, state="running")
            s.add(sc)
            s.commit()
            league.count_results(s, sc, ev, now + 60)
            got.append([(n.kind, n.penalty_kind, n.value) for n in s.exec(select(Notice).where(Notice.server_id == sid))])
            assert not s.exec(select(Penalty).where(Penalty.server_id == sid)).all()   # a warning, never a penalty by itself
    assert got[0] == [("cuts", "time", 3000)]   # 3 cuts = one full step of 2
    assert got[1] == got[0]   # the second league counts the same file: the warning belongs to the file and is not doubled


def test_nascar_scoring_adds_stage_points_to_the_race_points_and_counts_stage_wins():
    G1, G2, G3, G9 = ("7656119000000000" + n for n in "1239")
    sid = client.post("/api/v1/servers", json={"name": "NascarServer"}).json()["id"]
    d = Path(settings.data_dir) / "instances" / str(sid) / "results"
    d.mkdir(parents=True, exist_ok=True)
    cars = [("76561190000000001", "Ann"), ("76561190000000002", "Bob"), ("76561190000000003", "Cat"), ("76561190000000009", "Dir")]
    (d / "2026_10_30_1_00_RACE.json").write_text(json.dumps({"Type": "RACE", "TrackName": "t", "Laps": [], "Result": [
        {"DriverName": n, "DriverGuid": g, "TotalTime": 600000 + i * 1000} for i, (g, n) in enumerate(cars)]}))
    # Bob led stage 1, Ann stage 2; the director (9, non-racing) is in the recorded order but takes no place
    (d / "2026_10_30_1_00_RACE.stages").write_text(json.dumps({"stages": [{"stage": 1, "order": ["76561190000000002", "76561190000000009", "76561190000000001", "76561190000000003"]}, {"stage": 2, "order": ["76561190000000001", "76561190000000002", "76561190000000003"]}]}))
    cid = client.post("/api/v1/championships", json={"name": "Cup"}).json()["id"]
    assert client.put(f"/api/v1/championships/{cid}/rulebook", json={"scoring": {"table": [40, 35, 34, 33], "stage_points": [10, 9, 8]}}).status_code == 200
    assert client.post(f"/api/v1/championships/{cid}/members", json={"guid": "76561190000000009", "name": "Dir", "non_racing": True}).status_code in (200, 201)
    assert client.post(f"/api/v1/championships/{cid}/events", json={"server_id": sid, "filename": "2026_10_30_1_00_RACE.json"}).status_code == 201
    st = {s["driver_guid"]: s for s in client.get(f"/api/v1/championships/{cid}/standings").json()}
    # Ann: P1 40 + stage 1 (second racing car: 9) + stage 2 (first: 10) = 59; Bob: P2 35 + 10 + 9 = 54; Cat: P3 34 + 8 + 8 = 50
    assert (st["76561190000000001"]["points"], st["76561190000000002"]["points"], st["76561190000000003"]["points"]) == (59, 54, 50)
    assert (st["76561190000000001"]["stage_points"], st["76561190000000001"]["stage_wins"], st["76561190000000002"]["stage_wins"]) == (19, 1, 1)
    assert "76561190000000009" not in st, "the director does not score"
    race = client.get(f"/api/v1/championships/{cid}/races").json()[0]
    ann = next(r for r in race["classification"] if r["driver_guid"] == "76561190000000001")
    assert ann["points"] == 40 and ann["stage_points"] == 19 and ann["total_points"] == 59 and [(x["stage"], x["place"]) for x in ann["stages"]] == [(1, 2), (2, 1)]
    # a league without stage points scores the same file as before
    cid2 = client.post("/api/v1/championships", json={"name": "Plain"}).json()["id"]
    client.post(f"/api/v1/championships/{cid2}/events", json={"server_id": sid, "filename": "2026_10_30_1_00_RACE.json"})
    plain = {s["driver_guid"]: s for s in client.get(f"/api/v1/championships/{cid2}/standings").json()}
    assert plain["76561190000000001"]["points"] == 25 and plain["76561190000000001"]["stage_points"] == 0


def test_the_stage_order_of_a_race_without_its_own_file_comes_from_the_journal_written_before_it(tmp_path):
    from app.results import STAGES_PENDING, read_stages
    race = tmp_path / "2026_10_30_2_00_RACE.json"
    race.write_text("{}")
    (tmp_path / STAGES_PENDING).write_text(json.dumps({"at": race.stat().st_mtime - 5, "stages": [{"stage": 1, "order": ["1", "2"]}]}))
    assert read_stages(race) == [{"stage": 1, "order": ["1", "2"]}]
    later = tmp_path / "2026_10_30_3_00_RACE.json"   # another race written after the first one took the journal: not its own
    later.write_text("{}")
    import os
    os.utime(later, (race.stat().st_mtime + 60, race.stat().st_mtime + 60))
    assert read_stages(later) == []
    assert read_stages(tmp_path / "2026_10_30_9_00_RACE.json") == []


def test_a_journal_whose_race_never_heard_the_session_end_is_given_to_that_race_before_it_is_overwritten_and_never_to_the_next_one(tmp_path):
    import os
    from app.results import STAGES_PENDING, STAGES_SUFFIX, claim_orphan, pending_is_unclaimed, read_stages
    first = tmp_path / "2026_10_30_2_00_RACE.json"
    first.write_text("{}")
    at = first.stat().st_mtime - 5
    (tmp_path / STAGES_PENDING).write_text(json.dumps({"at": at, "stages": [{"stage": 1, "order": ["1"]}]}))
    assert pending_is_unclaimed(tmp_path, first.name), "the race that wrote it may claim it"
    second = tmp_path / "2026_10_30_4_00_RACE.json"   # the next race: the first one's result already exists after the journal
    second.write_text("{}")
    os.utime(second, (at + 7200, at + 7200))
    assert not pending_is_unclaimed(tmp_path, second.name), "a journal older than another race result is not this race's"
    claim_orphan(tmp_path)   # the next race is about to write its own journal
    assert not (tmp_path / STAGES_PENDING).exists() and read_stages(first) == [{"stage": 1, "order": ["1"]}]
    assert (first.with_suffix(STAGES_SUFFIX)).is_file() and read_stages(second) == []


def test_a_late_session_end_of_one_race_does_not_take_the_journal_of_the_next_race(tmp_path):
    import os
    from app.results import STAGES_PENDING, pending_is_unclaimed
    a = tmp_path / "2026_10_30_2_00_RACE.json"
    a.write_text("{}")
    (tmp_path / STAGES_PENDING).write_text(json.dumps({"at": a.stat().st_mtime + 3600, "stages": []}))   # B's journal, written an hour after A's result
    assert not pending_is_unclaimed(tmp_path, a.name)


def test_a_result_counted_without_points_is_listed_but_adds_nothing_and_can_be_flipped():
    sid = client.post("/api/v1/servers", json={"name": "ChampPractice"}).json()["id"]
    _write_race_result(sid, "race.json", [{"DriverName": "Alice", "DriverGuid": "1", "TotalTime": 600000}, {"DriverName": "Bob", "DriverGuid": "2", "TotalTime": 605000}])
    _write_race_result(sid, "practice.json", [{"DriverName": "Bob", "DriverGuid": "2", "TotalTime": 600000}, {"DriverName": "Alice", "DriverGuid": "1", "TotalTime": 605000}])
    cid = client.post("/api/v1/championships", json={"name": "Practice Cup"}).json()["id"]
    url = f"/api/v1/championships/{cid}"
    assert client.post(f"{url}/events", json={"server_id": sid, "filename": "race.json"}).json()["scores"] is True
    prac = client.post(f"{url}/events", json={"server_id": sid, "filename": "practice.json", "scores": False}).json()
    assert prac["scores"] is False
    standings = {s["driver_guid"]: s for s in client.get(f"{url}/standings").json()}
    assert standings["1"]["points"] == 25 and standings["2"]["points"] == 18 and standings["1"]["races"] == 1, "the practice adds nothing"
    races = client.get(f"{url}/races").json()
    assert [(r["filename"], r["scores"]) for r in races] == [("race.json", True), ("practice.json", False)], "but it is listed with its classification"
    assert [e["driver_guid"] for e in races[1]["classification"]] == ["2", "1"] and all(e["points"] == 0 for e in races[1]["classification"])
    flipped = client.patch(f"{url}/events/{prac['id']}", json={"scores": True})
    assert flipped.status_code == 200 and flipped.json()["scores"] is True
    assert {s["driver_guid"]: s["points"] for s in client.get(f"{url}/standings").json()} == {"1": 43, "2": 43}, "flipped: it counts at once"
    assert client.patch(f"{url}/events/9999", json={"scores": False}).status_code == 404
    assert client.patch(f"{url}/events/{prac['id']}", json={}).status_code == 422


def test_a_practice_event_with_count_only_league_is_counted_without_points_and_keeps_its_entry_list_open():
    import os, time
    from sqlmodel import Session, select
    from app import league
    from app.db import engine
    from app.models import ChampionshipEvent, Event, Schedule
    sid = client.post("/api/v1/servers", json={"name": "Práctica liga"}).json()["id"]
    lg = client.post("/api/v1/championships", json={"name": "Liga práctica"}).json()["id"]
    _write_race_result(sid, "prac.json", [{"DriverName": "Alice", "DriverGuid": "1", "TotalTime": 600000}])
    now = time.time()
    os.utime(Path(settings.data_dir) / "instances" / str(sid) / "results" / "prac.json", (now - 60, now - 60))
    session = {"name": "p", "track": "spa", "cars": ["a"]}
    api = "/api/v1/events"
    both = client.post(api, json={"title": "x", "session": session, "league_id": lg, "count_only_league_id": lg})
    assert both.status_code == 422, "a roster league and a count-only league do not go together"
    made = client.post(api, json={"title": "Pretemporada", "session": session, "count_only_league_id": lg})
    assert made.status_code == 201 and made.json()["count_only_league_id"] == lg and made.json()["league_id"] is None
    eid = made.json()["id"]
    old_client_put = client.put(f"{api}/{eid}", json={"title": "Pretemporada 2", "session": session})   # an older panel does not send the new field
    assert old_client_put.json()["count_only_league_id"] == lg, "it keeps what was saved"
    assert client.put(f"{api}/{eid}", json={"title": "P", "session": session, "league_id": lg}).json()["count_only_league_id"] is None, "naming a roster league takes it over"
    assert client.put(f"{api}/{eid}", json={"title": "P", "session": session, "count_only_league_id": lg}).json()["league_id"] is None
    with Session(engine) as s:
        ev = s.get(Event, eid)
        sc = Schedule(event_id=eid, server_id=sid, start_at=now - 1800, state="running")
        s.add(sc)
        s.commit()
        assert league.count_results(s, sc, ev, now + 60) == 0, "no counted race for the suspensions"
        row = s.exec(select(ChampionshipEvent).where(ChampionshipEvent.championship_id == lg)).one()
        assert row.filename == "prac.json" and row.scores is False and row.event_id == eid
        assert league.count_results(s, sc, ev, now + 60) == 0 and len(s.exec(select(ChampionshipEvent).where(ChampionshipEvent.championship_id == lg)).all()) == 1
    assert client.get(f"/api/v1/championships/{lg}/standings").json() == []
    assert [r["scores"] for r in client.get(f"/api/v1/championships/{lg}/races").json()] == [False]


def test_a_counted_race_is_named_after_the_event_that_ran_it_when_the_result_has_no_name():
    from sqlmodel import Session
    from app.db import engine
    from app.models import ChampionshipEvent, Event
    sid = client.post("/api/v1/servers", json={"name": "ChampTitle"}).json()["id"]
    _write_race_result(sid, "titled.json", [{"DriverName": "Alice", "DriverGuid": "1", "TotalTime": 600000}])
    _write_race_result(sid, "byhand.json", [{"DriverName": "Alice", "DriverGuid": "1", "TotalTime": 600000}])
    cid = client.post("/api/v1/championships", json={"name": "Title Cup"}).json()["id"]
    with Session(engine) as s:
        ev = Event(title="Daytona 500", data={"name": "r", "track": "spa", "cars": ["a"]})
        s.add(ev)
        s.commit()
        s.add(ChampionshipEvent(championship_id=cid, server_id=sid, filename="titled.json", event_id=ev.id, session_type="Race"))
        s.add(ChampionshipEvent(championship_id=cid, server_id=sid, filename="byhand.json", session_type="Race"))
        s.commit()
    assert [r["name"] for r in client.get(f"/api/v1/championships/{cid}/races").json()] == ["Daytona 500", None], "an event's title; a result added by hand keeps the site's fallback"


def test_a_result_added_by_hand_is_linked_to_the_schedule_that_ran_it():
    import os, time
    from sqlmodel import Session
    from app.db import engine
    from app.models import Event, Schedule
    sid = client.post("/api/v1/servers", json={"name": "ChampHand"}).json()["id"]
    _write_race_result(sid, "ran.json", [{"DriverName": "Alice", "DriverGuid": "1", "TotalTime": 600000}])
    _write_race_result(sid, "stray.json", [{"DriverName": "Alice", "DriverGuid": "1", "TotalTime": 600000}])
    now = time.time()
    os.utime(Path(settings.data_dir) / "instances" / str(sid) / "results" / "ran.json", (now, now))
    os.utime(Path(settings.data_dir) / "instances" / str(sid) / "results" / "stray.json", (now - 86400, now - 86400))
    with Session(engine) as s:
        ev = Event(title="Pretemporada", data={"name": "r", "track": "spa", "cars": ["a"]})
        s.add(ev)
        s.commit()
        s.add(Schedule(event_id=ev.id, server_id=sid, start_at=now - 3600, state="done"))
        s.commit()
        eid = ev.id
    cid = client.post("/api/v1/championships", json={"name": "Hand Cup"}).json()["id"]
    assert client.post(f"/api/v1/championships/{cid}/events", json={"server_id": sid, "filename": "ran.json"}).json()["event_id"] == eid
    assert client.post(f"/api/v1/championships/{cid}/events", json={"server_id": sid, "filename": "stray.json"}).json()["event_id"] is None, "no schedule behind it: unlinked"


def test_a_driver_who_drove_no_lap_never_scores_and_the_league_sets_the_minimum_share_of_laps():
    sid = client.post("/api/v1/servers", json={"name": "DnfServer"}).json()["id"]
    d = Path(settings.data_dir) / "instances" / str(sid) / "results"
    d.mkdir(parents=True, exist_ok=True)
    G = {n: "7656119000000010" + str(i) for i, n in enumerate(("Ann", "Bob", "Cat", "Dan"))}
    laps = [{"DriverGuid": G["Ann"], "DriverName": "Ann", "LapTime": 60000 + i, "Timestamp": 60000 * i} for i in range(1, 11)] + \
           [{"DriverGuid": G["Bob"], "DriverName": "Bob", "LapTime": 61000, "Timestamp": 61000 * i} for i in range(1, 10)] + \
           [{"DriverGuid": G["Cat"], "DriverName": "Cat", "LapTime": 70000, "Timestamp": 70000 * i} for i in range(1, 4)]   # Ann 10 laps, Bob 9, Cat 3, Dan none
    (d / "2026_11_10_1_00_RACE.json").write_text(json.dumps({"Type": "RACE", "TrackName": "t", "Laps": laps, "Result": [
        {"DriverName": n, "DriverGuid": g, "TotalTime": 600000 + i * 1000} for i, (n, g) in enumerate(G.items())]}))

    def run(pct):
        cid = client.post("/api/v1/championships", json={"name": f"Min{pct}"}).json()["id"]
        if pct is not None:
            assert client.put(f"/api/v1/championships/{cid}/rulebook", json={"scoring": {"table": [25, 18, 15, 12], "min_laps_pct": pct}}).status_code == 200
        assert client.post(f"/api/v1/championships/{cid}/events", json={"server_id": sid, "filename": "2026_11_10_1_00_RACE.json"}).status_code == 201
        race = client.get(f"/api/v1/championships/{cid}/races").json()[0]
        return {r["driver_guid"]: r for r in race["classification"]}, {s["driver_guid"]: s for s in client.get(f"/api/v1/championships/{cid}/standings").json()}

    rows, st = run(None)   # no minimum: Cat (3 of 10 laps) scores her place; Dan, who drove no lap, does not
    assert rows[G["Cat"]]["points"] == 15 and rows[G["Cat"]]["status"] == "" and rows[G["Dan"]]["points"] == 0 and rows[G["Dan"]]["status"] == "DNS"
    assert G["Dan"] not in st, "a driver who did not start is not in the table: he did not race"
    rows, st = run(75)   # 75 % of 10 laps = 8: Bob (9) scores, Cat (3) is a DNF
    assert rows[G["Bob"]]["points"] == 18 and rows[G["Cat"]]["points"] == 0 and rows[G["Cat"]]["status"] == "DNF" and rows[G["Cat"]]["position"] == 3
    assert st[G["Cat"]]["points"] == 0 and st[G["Cat"]]["races"] == 1 and st[G["Cat"]]["podiums"] == 0, "a DNF counts as a race but is no podium"
    assert client.put(f"/api/v1/championships/{client.post('/api/v1/championships', json={'name': 'x'}).json()['id']}/rulebook", json={"scoring": {"table": [1], "min_laps_pct": 101}}).status_code == 422


def test_a_dnf_below_the_minimum_scores_no_stage_points_either():
    sid = client.post("/api/v1/servers", json={"name": "DnfStageServer"}).json()["id"]
    d = Path(settings.data_dir) / "instances" / str(sid) / "results"
    d.mkdir(parents=True, exist_ok=True)
    A, B = "76561190000000201", "76561190000000202"
    laps = [{"DriverGuid": A, "DriverName": "Ann", "LapTime": 60000, "Timestamp": 60000 * i} for i in range(1, 11)] + [{"DriverGuid": B, "DriverName": "Bob", "LapTime": 70000, "Timestamp": 70000 * i} for i in range(1, 3)]
    (d / "2026_11_10_2_00_RACE.json").write_text(json.dumps({"Type": "RACE", "TrackName": "t", "Laps": laps, "Result": [{"DriverName": "Ann", "DriverGuid": A, "TotalTime": 600000}, {"DriverName": "Bob", "DriverGuid": B, "TotalTime": 700000}]}))
    (d / "2026_11_10_2_00_RACE.stages").write_text(json.dumps({"stages": [{"stage": 1, "order": [B, A]}]}))   # Bob led stage 1 and then stopped
    cid = client.post("/api/v1/championships", json={"name": "StageMin"}).json()["id"]
    assert client.put(f"/api/v1/championships/{cid}/rulebook", json={"scoring": {"table": [40, 35], "stage_points": [10, 9], "min_laps_pct": 50}}).status_code == 200
    client.post(f"/api/v1/championships/{cid}/events", json={"server_id": sid, "filename": "2026_11_10_2_00_RACE.json"})
    st = {s["driver_guid"]: s for s in client.get(f"/api/v1/championships/{cid}/standings").json()}
    assert st[B]["points"] == 0 and st[B]["stage_points"] == 0 and st[B]["stage_wins"] == 0 and st[A]["points"] == 40 + 9


def test_races_tell_whether_the_result_is_closed_where_each_penalty_came_from_and_the_laps_with_cuts():
    """What the site's ELO / safety rating reads (OPR WP elo_sync.py)."""
    G1, G2 = "76561190000000001", "76561190000000002"
    sid = client.post("/api/v1/servers", json={"name": "RatingFeed"}).json()["id"]
    _write_race_result(sid, "race.json", [{"DriverName": "Ann", "DriverGuid": G1, "TotalTime": 100}, {"DriverName": "Bob", "DriverGuid": G2, "TotalTime": 102}])
    path = Path(settings.data_dir) / "instances" / str(sid) / "results" / "race.json"
    data = json.loads(path.read_text())
    cid = client.post("/api/v1/championships", json={"name": "Feed"}).json()["id"]
    assert client.post(f"/api/v1/championships/{cid}/events", json={"server_id": sid, "filename": "race.json"}).status_code == 201

    def race():
        return client.get(f"/api/v1/championships/{cid}/races").json()[0]

    assert race()["closed"] is False and race()["classification"][0]["cut_laps"] is None   # no lap data: unknown, not zero
    data["Laps"] = [{"DriverGuid": G1, "LapTime": 50, "Cuts": 3}, {"DriverGuid": G1, "LapTime": 50, "Cuts": 0}, {"DriverGuid": G2, "LapTime": 51, "Cuts": 0}]
    path.write_text(json.dumps(data))
    assert {r["driver_guid"]: r["cut_laps"] for r in race()["classification"]} == {G1: 1, G2: 0}   # LAPS with a cut, not cuts
    base = f"/api/v1/servers/{sid}/results/race.json/penalties"
    made = client.post(base, json={"driver_guid": G2, "kind": "time", "value": 5, "reason": "contacto"})
    assert made.status_code == 201, made.text
    assert race()["penalties"][0]["source"] == "steward" and "created_by" not in race()["penalties"][0]
    assert client.post(f"{base}/close").status_code in (200, 201, 204)
    assert race()["closed"] is True


def test_a_confirmed_cuts_warning_is_still_reported_as_cuts():
    from types import SimpleNamespace as P

    from app.championship import _source
    assert [_source(P(auto_key=k, reason=r)) for k, r in (("cuts:3", "x"), ("flag:1", "x"), (None, "Cortes de pista: 15"), (None, "Contacto"))] == ["cuts", "flag", "cuts", "steward"]


def test_a_result_older_than_a_month_is_closed_by_itself():
    from datetime import datetime, timedelta

    from app.results import aged_out
    name = lambda days: (datetime.now() - timedelta(days=days)).strftime("%Y_%-m_%-d_5_3_RACE.json")
    assert [aged_out(name(d)) for d in (1, 29, 32)] == [False, False, True] and not aged_out("race.json") and not aged_out("2026_13_40_1_1_RACE.json")
    sid = client.post("/api/v1/servers", json={"name": "Aged"}).json()["id"]
    old = name(40)
    _write_race_result(sid, old, [{"DriverName": "Ann", "DriverGuid": "76561190000000001", "TotalTime": 100}])
    base = f"/api/v1/servers/{sid}/results/{old}/penalties"
    assert client.post(base, json={"driver_guid": "76561190000000001", "kind": "time", "value": 5, "reason": "tarde"}).status_code == 409
    assert client.get(f"{base}/notices").json()["closed"] is True
    assert client.delete(f"{base}/close").status_code == 409


def test_whoever_the_panel_had_as_pace_car_does_not_count():
    """Not in the roster: only the .pace file written at the end of the session says it."""
    from types import SimpleNamespace
    from app.racecontrol import _pace_seen, claim_pace
    sid = client.post("/api/v1/servers", json={"name": "Pace seen"}).json()["id"]
    pace = "76561190000000077"
    _write_race_result(sid, "2026_3_4_20_5_RACE.json", [
        {"DriverName": "Safety", "DriverGuid": pace, "TotalTime": 100},
        {"DriverName": "Ann", "DriverGuid": "76561190000000001", "TotalTime": 101}])
    _pace_seen[sid] = {pace}
    claim_pace(sid, "results/2026_3_4_20_5_RACE.json")
    assert sid not in _pace_seen
    from app.live import racecontrol as live_rc
    late = client.post("/api/v1/servers", json={"name": "Pace late"}).json()["id"]
    _write_race_result(late, "late.json", [])
    live_rc._states[late] = SimpleNamespace(pace_guid=pace)   # assigned a moment before the end: no periodic look saw him
    claim_pace(late, "late.json")
    live_rc._states.pop(late)
    from app.results import read_pace
    from app.servers import result_path
    assert read_pace(result_path(late, "late.json")) == {pace}
    cid = client.post("/api/v1/championships", json={"name": "Pace seen"}).json()["id"]
    assert client.post(f"/api/v1/championships/{cid}/events", json={"server_id": sid, "filename": "2026_3_4_20_5_RACE.json"}).status_code == 201
    race = client.get(f"/api/v1/championships/{cid}/races").json()[0]
    assert [(r["driver_name"], r["position"]) for r in race["classification"]] == [("Ann", 1)]
    assert client.get(f"/api/v1/servers/{sid}/results/2026_3_4_20_5_RACE.json/parsed").json()["non_racing"] == [pace]


def test_elo_exempt_is_its_own_flag_and_an_older_panel_keeps_it():
    cid = client.post("/api/v1/championships", json={"name": "Invitados"}).json()["id"]
    url, g = f"/api/v1/championships/{cid}/members", "76561190000000042"
    assert client.post(url, json={"guid": g, "elo_exempt": True}).json()["elo_exempt"] is True
    row = client.post(url, json={"guid": g, "name": "Invitado"}).json()   # a save that does not send it
    assert row["elo_exempt"] is True and row["exempt"] is False


def test_the_result_carries_the_contacts_of_each_driver_and_only_a_count():
    from app.live.board import Driver
    from app.racecontrol import claim_contacts
    sid = client.post("/api/v1/servers", json={"name": "Contacts"}).json()["id"]
    _write_race_result(sid, "2026_3_5_20_5_RACE.json", [{"DriverName": "Ann", "DriverGuid": "76561190000000001", "TotalTime": 100}])
    clean = Driver(car_id=1, guid="76561190000000002", name="Clean")
    ann = Driver(car_id=0, guid="76561190000000001", name="Ann", hits=3, hits_car=2, hits_by={"76561190000000001": [2, 1]})
    claim_contacts(sid, "results/2026_3_5_20_5_RACE.json", [ann, clean])
    from app.results import parse_result_file
    from app.servers import result_path
    assert parse_result_file(result_path(sid, "2026_3_5_20_5_RACE.json"))["contacts"] == {"76561190000000001": {"car": 2, "wall": 1}}
    _write_race_result(sid, "2026_3_5_21_5_RACE.json", [])
    assert parse_result_file(result_path(sid, "2026_3_5_21_5_RACE.json"))["contacts"] == {}


def test_a_shared_car_credits_each_contact_to_who_sat_in_it_at_the_time():
    from app.live.board import Driver
    from app.racecontrol import claim_contacts
    sid = client.post("/api/v1/servers", json={"name": "Shared contacts"}).json()["id"]
    _write_race_result(sid, "2026_3_6_20_5_RACE.json", [])
    car = Driver(car_id=0, guid="76561190000000002", name="B", hits=3, hits_car=3, hits_by={"76561190000000001": [2, 0], "76561190000000002": [1, 0]})   # A drove, then B
    claim_contacts(sid, "results/2026_3_6_20_5_RACE.json", [car])
    from app.results import read_contacts
    from app.servers import result_path
    assert read_contacts(result_path(sid, "2026_3_6_20_5_RACE.json")) == {"76561190000000001": {"car": 2, "wall": 0}, "76561190000000002": {"car": 1, "wall": 0}}
