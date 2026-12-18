"""Roster preview (POST /championships/{id}/preview-entries) and extracted read-only helper `league.roster_entries`."""

import secrets
import time
from datetime import UTC, datetime

import pytest
from conftest import ADMIN
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlmodel import Session

from app import content, discord, metrics
from app.auth import _sha
from app.db import engine
from app.league import session_for
from app.main import app
from app.models import Activity, Event, LeagueMember, LeagueSuspension, Token, User

V = "/api/v1"
api = TestClient(app, headers=ADMIN)


def _client_with_role(role: str) -> TestClient:
    raw = secrets.token_urlsafe(16)
    with Session(engine) as s:
        u = User(username=f"prev-{role}-{raw[:6]}", role=role)
        s.add(u)
        s.commit()
        s.add(Token(user_id=u.id, token_hash=_sha(raw), name="t", created_at=datetime.now(UTC)))
        s.commit()
    return TestClient(app, headers={"Authorization": f"Bearer {raw}"})


def _entry_dicts(entries) -> list[dict]:
    return [
        {
            "model": e.model,
            "driver_name": e.driver_name,
            "team": e.team,
            "guid": e.guid,
            "skin": e.skin,
            "fixed_setup": e.fixed_setup,
            "spectator": e.spectator,
        }
        for e in entries
    ]


def test_preview_entries_equals_session_for_shared_cars_casters_and_pace_car(monkeypatch):
    setups = content.setups_dir()
    for name in ("drv_setup", "league_audi", "event_bmw"):
        (setups / f"{name}.ini").write_text("[FUEL]\nVALUE=10\n")

    lg = api.post(
        f"{V}/championships",
        json={
            "name": "Liga Preview Endurance",
            "practice_required": True,
            "practice_laps": 2,
            "practice_days": 7,
            "car_setups": {"audi": "league_audi"},
        },
    ).json()
    cid = lg["id"]

    G_PACE = "76561198111000001"
    G_A = "76561198111000002"
    G_B = "76561198111000003"
    G_C = "76561198111000004"
    G_D = "76561198111000005"
    G_CAST1 = "76561198111000006"
    G_CAST2 = "76561198111000007"
    G_SUSP = "76561198111000008"
    G_LOW = "76561198111000009"

    members = [
        {"guid": G_PACE, "name": "Zeta Pace", "car": "bmw", "skin": "pace_skin", "non_racing": True, "in_pits": False},
        {"guid": G_A, "name": "Ana", "team": "Rojo", "car": "bmw", "skin": "red_1", "fixed_setup": "drv_setup"},
        {"guid": G_B, "name": "Beto", "team": "rojo", "car": "bmw", "skin": "red_2"},
        {"guid": G_C, "name": "Carla", "team": "Azul", "car": "audi", "skin": "blue_1", "exempt": True},
        {"guid": G_D, "name": "Diego", "team": "", "car": "ferrari", "skin": "ferr_1"},
        {"guid": G_CAST1, "name": "Alba Caster", "car": "bmw", "non_racing": True, "in_pits": True},
        {"guid": G_CAST2, "name": "Braulio Caster", "car": "bmw", "non_racing": True, "in_pits": True},
        {"guid": G_SUSP, "name": "Santi", "car": "bmw"},
        {"guid": G_LOW, "name": "Luis", "car": "bmw"},
    ]
    for m in members:
        assert api.post(f"{V}/championships/{cid}/members", json=m).status_code == 200

    assert api.post(
        f"{V}/championships/{cid}/suspensions",
        json={"guid": G_SUSP, "kind": "ban", "reason": "Conducta antideportiva"},
    ).status_code == 201

    now = time.time()
    with Session(engine) as s:
        for guid, cuts in (
            (G_A, 0), (G_A, 0),
            (G_B, 0), (G_B, 0),
            (G_D, 0), (G_D, 0),
            (G_SUSP, 0), (G_SUSP, 0),
            (G_LOW, 0), (G_LOW, 1),
        ):
            s.add(Activity(ts=now - 60, server_id=1, kind="lap", guid=guid, value=90000, cuts=cuts))
        s.commit()

    alerts: list[str] = []
    monkeypatch.setattr(discord, "alert", alerts.append)

    body = {
        "cars": ["bmw", "audi"],
        "team_cars": True,
        "spectator_slots": 1,
        "endurance_off": False,
        "car_setups": {"bmw": "event_bmw"},
    }
    r = api.post(f"{V}/championships/{cid}/preview-entries", json=body)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["error"] is None
    assert alerts == [], "preview must never send Discord alerts"

    with Session(engine) as s:
        ev = Event(title="Ronda 1", data={"name": "Endurance", "track": "spa", **body}, league_id=cid)
        sf = session_for(s, ev, time.time(), notify=False)
    assert data["entries"] == _entry_dicts(sf.entries)

    assert data["entries"] == [
        {"model": "bmw", "driver_name": "Zeta Pace", "team": "", "guid": G_PACE, "skin": "pace_skin", "fixed_setup": "event_bmw", "spectator": False},
        {"model": "bmw", "driver_name": "Ana", "team": "Rojo", "guid": f"{G_A};{G_B}", "skin": "red_1", "fixed_setup": "drv_setup", "spectator": False},
        {"model": "audi", "driver_name": "Carla", "team": "Azul", "guid": G_C, "skin": "blue_1", "fixed_setup": "league_audi", "spectator": False},
        {"model": "bmw", "driver_name": "Diego", "team": "", "guid": G_D, "skin": "", "fixed_setup": "event_bmw", "spectator": False},
        {"model": "bmw", "driver_name": "Spectator", "team": "", "guid": f"{G_CAST1};{G_CAST2}", "skin": "", "fixed_setup": "event_bmw", "spectator": True},
    ]
    assert data["excluded"] == [
        {"guid": G_SUSP, "name": "Santi", "reason": "suspended", "laps": 2, "needed": 2},
        {"guid": G_LOW, "name": "Luis", "reason": "practice", "laps": 1, "needed": 2},
    ]

    # endurance_off=True keeps every racer and every caster in their own slot and matches session_for
    body_off = {**body, "endurance_off": True}
    r_off = api.post(f"{V}/championships/{cid}/preview-entries", json=body_off)
    assert r_off.status_code == 200
    assert alerts == []
    with Session(engine) as s:
        ev_off = Event(title="Ronda 1", data={"name": "Endurance", "track": "spa", **body_off}, league_id=cid)
        sf_off = session_for(s, ev_off, time.time(), notify=True)
    assert r_off.json()["entries"] == _entry_dicts(sf_off.entries)
    assert len(r_off.json()["entries"]) == 7
    assert len(alerts) == 2 and "Santi" in alerts[0] and "Luis (1/2)" in alerts[1]


def test_preview_entries_errors_return_200_with_excluded_and_unknown_league_is_404(monkeypatch):
    alerts: list[str] = []
    monkeypatch.setattr(discord, "alert", alerts.append)

    assert api.post(f"{V}/championships/999999/preview-entries", json={"cars": ["bmw"]}).status_code == 404

    # 1) Nobody eligible: 200 with error and excluded still filled
    lg = api.post(
        f"{V}/championships",
        json={"name": "Liga Nadie", "practice_required": True, "practice_laps": 3, "practice_days": 7},
    ).json()
    cid = lg["id"]
    G1, G2 = "76561198111000101", "76561198111000102"
    assert api.post(f"{V}/championships/{cid}/members", json={"guid": G1, "name": "Uno", "car": "bmw"}).status_code == 200
    assert api.post(f"{V}/championships/{cid}/members", json={"guid": G2, "name": "Dos", "car": "bmw"}).status_code == 200
    assert api.post(f"{V}/championships/{cid}/suspensions", json={"guid": G1, "kind": "races", "races": 1, "reason": "Choque"}).status_code == 201

    r = api.post(f"{V}/championships/{cid}/preview-entries", json={"cars": ["bmw"]})
    assert r.status_code == 200
    data = r.json()
    assert data["entries"] == []
    assert data["excluded"] == [
        {"guid": G1, "name": "Uno", "reason": "suspended", "laps": 0, "needed": 3},
        {"guid": G2, "name": "Dos", "reason": "practice", "laps": 0, "needed": 3},
    ]
    assert data["error"] == "league 'Liga Nadie': no driver is eligible (roster empty or practice requirement not met)"

    with Session(engine) as s:
        ev = Event(title="R1", data={"name": "r1", "track": "spa", "cars": ["bmw"]}, league_id=cid)
        with pytest.raises(HTTPException) as exc:
            session_for(s, ev, time.time(), notify=True)
    assert exc.value.status_code == 409 and exc.value.detail == data["error"]

    # 2) No cars: 200 with error and excluded still filled
    G3 = "76561198111000103"
    assert api.post(f"{V}/championships/{cid}/members", json={"guid": G3, "name": "Tres", "car": "bmw", "exempt": True}).status_code == 200
    r_nocars = api.post(f"{V}/championships/{cid}/preview-entries", json={"cars": []})
    assert r_nocars.status_code == 200
    nocars = r_nocars.json()
    assert nocars["entries"] == []
    assert nocars["error"] == "a league event needs cars"
    assert [x["guid"] for x in nocars["excluded"]] == [G1, G2]

    # 3) More than 50 slots (both direct and after share_cars): 200 with error and excluded still filled
    lg50 = api.post(f"{V}/championships", json={"name": "Liga Llena"}).json()
    cid50 = lg50["id"]
    G_OUT = "76561198111000999"
    with Session(engine) as s:
        for i in range(51):
            s.add(LeagueMember(championship_id=cid50, guid=f"765611981110010{i:02d}", name=f"Piloto {i:02d}", car="bmw"))
        s.add(LeagueMember(championship_id=cid50, guid=G_OUT, name="Fuera", car="bmw"))
        s.add(LeagueSuspension(championship_id=cid50, guid=G_OUT, name="Fuera", kind="ban", reason="Baneado"))
        s.commit()

    r50 = api.post(f"{V}/championships/{cid50}/preview-entries", json={"cars": ["bmw"]})
    assert r50.status_code == 200
    d50 = r50.json()
    assert d50["entries"] == []
    assert d50["error"] == "league 'Liga Llena': 51 drivers; a server takes 50"
    assert d50["excluded"] == [{"guid": G_OUT, "name": "Fuera", "reason": "suspended", "laps": 0, "needed": 0}]

    with Session(engine) as s:
        ev50 = Event(title="R50", data={"name": "r50", "track": "spa", "cars": ["bmw"]}, league_id=cid50)
        with pytest.raises(HTTPException) as exc50:
            session_for(s, ev50, time.time(), notify=True)
    assert exc50.value.status_code == 409 and exc50.value.detail == d50["error"]

    # With team_cars=True and no teams shared, still 51 slots -> 200 with slots error
    r50_team = api.post(f"{V}/championships/{cid50}/preview-entries", json={"cars": ["bmw"], "team_cars": True})
    assert r50_team.status_code == 200
    d50_team = r50_team.json()
    assert d50_team["entries"] == []
    assert d50_team["error"] == "league 'Liga Llena': 51 slots; a server takes 50"
    assert d50_team["excluded"] == [{"guid": G_OUT, "name": "Fuera", "reason": "suspended", "laps": 0, "needed": 0}]

    # Sharing one car shrinks 51 drivers into 50 slots -> valid
    with Session(engine) as s:
        for i in (0, 1):
            m = s.get(LeagueMember, (cid50, f"765611981110010{i:02d}"))
            m.team = "Equipo Uno"
            s.add(m)
        s.commit()
    r50_fit = api.post(f"{V}/championships/{cid50}/preview-entries", json={"cars": ["bmw"], "team_cars": True})
    assert r50_fit.status_code == 200
    assert r50_fit.json()["error"] is None and len(r50_fit.json()["entries"]) == 50

    assert alerts == [], "none of the preview calls or failed session_for calls may send Discord alerts"


def test_preview_entries_suspension_kinds_and_archived_league(monkeypatch):
    monkeypatch.setattr(discord, "alert", lambda _msg: pytest.fail("preview must not alert"))

    lg = api.post(f"{V}/championships", json={"name": "Liga Susp Preview"}).json()
    cid = lg["id"]
    G_OK = "76561198111002001"
    G_QUALY = "76561198111002002"
    G_GRID = "76561198111002003"
    G_TIME_OLD = "76561198111002004"
    G_TIME_LIVE = "76561198111002005"

    for guid, name in (
        (G_OK, "Ok"),
        (G_QUALY, "Qualy"),
        (G_GRID, "Grid"),
        (G_TIME_OLD, "Old"),
        (G_TIME_LIVE, "Live"),
    ):
        assert api.post(f"{V}/championships/{cid}/members", json={"guid": guid, "name": name, "car": "bmw"}).status_code == 200

    assert api.post(f"{V}/championships/{cid}/suspensions", json={"guid": G_QUALY, "kind": "qualy", "races": 1, "reason": "Sin qualy"}).status_code == 201
    assert api.post(f"{V}/championships/{cid}/suspensions", json={"guid": G_GRID, "kind": "grid", "places": 5, "reason": "Parrilla"}).status_code == 201
    assert api.post(f"{V}/championships/{cid}/suspensions", json={"guid": G_TIME_LIVE, "kind": "time", "days": 2, "reason": "Suspendido"}).status_code == 201
    with Session(engine) as s:
        s.add(LeagueSuspension(championship_id=cid, guid=G_TIME_OLD, name="Old", kind="time", until=time.time() - 60, reason="Expirada"))
        s.commit()

    r = api.post(f"{V}/championships/{cid}/preview-entries", json={"cars": ["bmw"]})
    assert r.status_code == 200
    d = r.json()
    assert d["error"] is None
    assert sorted(e["guid"] for e in d["entries"]) == sorted([G_OK, G_QUALY, G_GRID, G_TIME_OLD])
    assert d["excluded"] == [{"guid": G_TIME_LIVE, "name": "Live", "reason": "suspended", "laps": 0, "needed": 0}]

    # Archived league: 200 with error and excluded still filled
    assert api.post(f"{V}/championships/{cid}/archive", json={"confirm": "Liga Susp Preview"}).status_code == 200
    r_arch = api.post(f"{V}/championships/{cid}/preview-entries", json={"cars": ["bmw"]})
    assert r_arch.status_code == 200
    d_arch = r_arch.json()
    assert d_arch["entries"] == []
    assert d_arch["error"] == "league 'Liga Susp Preview' is archived: its events can no longer run"
    assert d_arch["excluded"] == [{"guid": G_TIME_LIVE, "name": "Live", "reason": "suspended", "laps": 0, "needed": 0}]


def test_preview_entries_settles_pending_metrics_and_enforces_auth():
    lg = api.post(
        f"{V}/championships",
        json={"name": "Liga Metrics", "practice_required": True, "practice_laps": 1, "practice_days": 7},
    ).json()
    cid = lg["id"]
    G = "76561198111003001"
    assert api.post(f"{V}/championships/{cid}/members", json={"guid": G, "name": "Recien", "car": "bmw"}).status_code == 200

    metrics.enqueue(1, "lap", guid=G, value=88000, cuts=0)
    r = api.post(f"{V}/championships/{cid}/preview-entries", json={"cars": ["bmw"]})
    assert r.status_code == 200
    assert r.json()["error"] is None
    assert [e["guid"] for e in r.json()["entries"]] == [G]
    assert r.json()["excluded"] == []

    # Same auth as league member routes (guard()): 401 anonymous, 403 non-admin on POST
    url = f"{V}/championships/{cid}/preview-entries"
    assert TestClient(app).post(url, json={"cars": ["bmw"]}).status_code == 401
    assert _client_with_role("driver").post(url, json={"cars": ["bmw"]}).status_code == 403
    assert _client_with_role("steward").post(url, json={"cars": ["bmw"]}).status_code == 403


def test_a_member_keeps_his_car_family_whatever_variant_the_event_runs(monkeypatch):
    """A roster saved with a variant (or with the family) on an event of another variant: everyone came out in the FIRST car of the event."""
    from app import carfamilies
    monkeypatch.setattr(carfamilies, "load", lambda: {"cam": {"name": "Camaro", "variants": {"SS": "cam_ss", "RC": "cam_rc"}}})
    cid = api.post(f"{V}/championships", json={"name": "Liga Familias"}).json()["id"]
    for guid, name, car in (("76561198111003001", "Variant", "cam_ss"), ("76561198111003002", "Family", "cam"), ("76561198111003003", "Other", "bmw")):
        assert api.post(f"{V}/championships/{cid}/members", json={"guid": guid, "name": name, "car": car, "skin": "s1"}).status_code == 200
    assert [m["car"] for m in api.get(f"{V}/championships/{cid}/members").json()] == ["cam", "bmw", "cam"], "a variant folder is saved as its family"
    for cars, want in ((["pace", "cam_rc"], "cam_rc"), (["pace", "cam"], "cam"), (["pace", "cam_ss"], "cam_ss")):
        r = api.post(f"{V}/championships/{cid}/preview-entries", json={"name": "r", "track": "spa", "cars": cars})
        got = {e["driver_name"]: (e["model"], e["skin"]) for e in r.json()["entries"]}
        assert got == {"Variant": (want, "s1"), "Family": (want, "s1"), "Other": ("pace", "")}, (cars, got)
