"""Fixed-setup check (app/setupcheck.py) and its two routes (app/racecontrol.py: POST setup-report from the website, GET setup-reports for /admin/setup)."""

import secrets
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import ADMIN
from fastapi.testclient import TestClient
from sqlmodel import Session

from app import content, setupcheck, supervisor
from app.auth import _sha
from app.config import settings
from app.db import engine
from app.live import acsp
from app.main import app
from app.models import Token, User

V = "/api/v1"
api = TestClient(app, headers=ADMIN)
ANA, BETO = "76561190000000001", "76561190000000002"
FIXED = "[CAR]\nMODEL=ks_bmw\n[__EXT_PATCH]\nVERSION=0.3.1\n[CAMBER_LF]\nVALUE=-30\n[SPRING_RATE_LF]\nVALUE=5\n[FRONT_BIAS]\nVALUE=58\n[WING_1]\nVALUE=4\n[NOTE]\nVALUE=50%\n"


class _Inst:
    running = True

    def __init__(self, client):
        self.acsp = client


def _client(role):
    raw = secrets.token_urlsafe(16)
    with Session(engine) as s:
        u = User(username=f"{role}-{raw[:5]}", role=role)
        s.add(u)
        s.commit()
        s.add(Token(user_id=u.id, token_hash=_sha(raw), name="t", created_at=datetime.now(UTC)))
        s.commit()
    return TestClient(app, headers={"Authorization": f"Bearer {raw}"})


@pytest.fixture
def live():
    """A running server: Ana in slot 3 with the fixed setup «gt3-fixed», Beto in slot 4 with none."""
    sid = api.post(f"{V}/servers", json={"name": "setup"}).json()["id"]
    c = acsp.ACSPClient(sid)
    c.cars[3] = {"driver_name": "Ana", "driver_guid": ANA}
    c.cars[4] = {"driver_name": "Beto", "driver_guid": BETO}
    supervisor._instances[sid] = _Inst(c)
    cfg = Path(settings.data_dir) / "instances" / str(sid) / "cfg"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "entry_list.ini").write_text("[CAR_3]\nMODEL=ks_bmw\nFIXED_SETUP=gt3-fixed.ini\n[CAR_4]\nMODEL=ks_bmw\n")
    (content.setups_dir() / "gt3-fixed.ini").write_text(FIXED)
    yield sid, c
    supervisor._instances.pop(sid, None)
    setupcheck._reports.clear()


def test_a_setup_file_gives_its_items_and_nothing_else():
    assert setupcheck.setup_values(FIXED) == {"CAMBER_LF": -30, "SPRING_RATE_LF": 5, "FRONT_BIAS": 58, "WING_1": 4}   # ([CAR], [__EXT_PATCH] and a non-integer VALUE are not items)
    assert setupcheck.setup_values("[A]\nVALUE=1\n[A]\nVALUE=2\n") == {"A": 2}, "a repeated section is read, not refused"
    assert setupcheck.setup_values("VALUE=1") is None


def test_the_verdict_of_each_case():
    fixed = {"CAMBER_LF": -30, "FRONT_BIAS": 58}
    assert setupcheck.compare(None, {"A": 1}, False, None)["status"] == "free"
    assert setupcheck.compare(None, {"A": 1}, False, "setup file missing or unreadable")["status"] == "config_error"
    assert setupcheck.compare(fixed, {"OTHER": 1}, False, None)["status"] == "config_error", "nothing in common is not OK"
    ok = setupcheck.compare(fixed, {"CAMBER_LF": -30, "FRONT_BIAS": 60}, False, None)
    assert ok["status"] == "ok" and ok["cockpit"] == [{"key": "FRONT_BIAS", "fixed": 58, "reported": 60}], "the brake bias is the driver's to change"
    bad = setupcheck.compare(fixed, {"CAMBER_LF": -10, "FRONT_BIAS": 58}, False, None)
    assert bad["status"] == "diff" and bad["diffs"] == [{"key": "CAMBER_LF", "fixed": -30, "reported": -10}]
    assert setupcheck.compare(fixed, {"CAMBER_LF": -30, "FRONT_BIAS": 58}, True, None)["status"] == "editable"
    part = setupcheck.compare(fixed, {"CAMBER_LF": -30}, False, None)
    assert part["status"] == "incomplete" and part["missing"] == ["FRONT_BIAS"], "a partial report is not OK"


def test_a_report_is_checked_against_the_slot_and_its_fixed_setup(live):
    sid, c = live
    web, url = _client("reporter"), f"{V}/servers/{sid}/race-control/setup-report"
    same = {"CAMBER_LF": -30, "SPRING_RATE_LF": 5, "FRONT_BIAS": 58, "WING_1": 4}
    assert web.post(url, json={"car_id": 3, "guid": BETO, "spinners": same}).status_code == 409, "the slot is Ana's"
    assert web.post(url, json={"car_id": 3, "guid": ANA, "spinners": {"bad name": 1}}).status_code == 422
    assert web.post(url, json={"car_id": 3, "guid": ANA, "spinners": same, "editable": False, "state": "legal"}).json() == {"status": "ok"}
    assert web.post(url, json={"car_id": 3, "guid": ANA, "spinners": {**same, "WING_1": 9}}).json() == {"status": "diff"}
    assert web.post(url, json={"car_id": 4, "guid": BETO, "spinners": same}).json() == {"status": "free"}
    rows = {r["car_id"]: r for r in api.get(f"{V}/servers/{sid}/race-control/setup-reports").json()["cars"]}
    assert rows[3]["status"] == "diff" and rows[3]["fixed"] == "gt3-fixed.ini" and rows[3]["diffs"] == [{"key": "WING_1", "fixed": 4, "reported": 9}] and rows[3]["name"] == "Ana"
    assert rows[4]["status"] == "free"
    assert web.get(f"{V}/servers/{sid}/race-control/setup-reports").status_code == 403, "the website's reporter token only reports"
    assert _client("driver").post(url, json={"car_id": 3, "guid": ANA, "spinners": same}).status_code == 403, "a driver's token cannot report for anyone"


def test_a_new_driver_in_the_slot_does_not_inherit_the_report_and_a_silent_fixed_car_shows(live):
    sid, c = live
    web = _client("reporter")
    web.post(f"{V}/servers/{sid}/race-control/setup-report", json={"car_id": 3, "guid": ANA, "spinners": {"CAMBER_LF": -10}})
    c.cars[3] = {"driver_name": "Ciro", "driver_guid": "76561190000000003"}   # Ana left, Ciro took the slot
    rows = {r["car_id"]: r for r in api.get(f"{V}/servers/{sid}/race-control/setup-reports").json()["cars"]}
    assert rows[3]["status"] == "no_report" and rows[3]["name"] == "Ciro" and rows[3]["fixed"] == "gt3-fixed.ini"
    assert 4 not in rows, "a car with no fixed setup and no report is not listed"


def test_a_late_report_of_the_previous_driver_does_not_replace_the_new_ones(live):
    sid, c = live
    assert not setupcheck.publish(sid, 3, ANA, "Ana", None, {"status": "ok"}, False, None, None, {}, lambda: "76561190000000003")
    assert not setupcheck._reports


def test_a_report_that_lands_after_the_driver_changed_keeps_the_new_drivers(live):
    sid, c = live
    assert setupcheck.publish(sid, 3, ANA, "Ana", None, {"status": "ok"}, False, None, None, {}, lambda: ANA)
    c.cars[3] = {"driver_name": "Ciro", "driver_guid": "76561190000000003"}
    assert setupcheck.publish(sid, 3, "76561190000000003", "Ciro", None, {"status": "diff"}, False, None, None, {}, lambda: "76561190000000003")
    setupcheck.publish(sid, 3, ANA, "Ana", None, {"status": "ok"}, False, None, None, {}, lambda: ANA)   # (Ana's late one, the occupant check fooled by the race)
    rows = {r["car_id"]: r for r in api.get(f"{V}/servers/{sid}/race-control/setup-reports").json()["cars"]}
    assert rows[3]["name"] == "Ciro" and rows[3]["status"] == "diff"


def test_an_old_report_expires(live, monkeypatch):
    sid, _c = live
    _client("reporter").post(f"{V}/servers/{sid}/race-control/setup-report", json={"car_id": 3, "guid": ANA, "spinners": {"CAMBER_LF": -30}})
    setupcheck._reports[(sid, 3, ANA)]["at"] -= setupcheck.LIVE_S + 1
    rows = {r["car_id"]: r for r in api.get(f"{V}/servers/{sid}/race-control/setup-reports").json()["cars"]}
    assert rows[3]["status"] == "no_report"
