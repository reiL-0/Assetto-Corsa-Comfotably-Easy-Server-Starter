"""Endurance, phase 1: classes with their balance of performance, the place inside each class, the team of the slot, and the pit-box cap of a track."""
import json

from conftest import ADMIN
from fastapi.testclient import TestClient

from app import classes, content
from app.main import app
from test_session import FORM, V, _install, _server, _touch

api = TestClient(app, headers=ADMIN)

CLASSES = [{"name": "HYPER", "models": ["bmw"], "ballast": 0}, {"name": "GT3", "models": ["audi"], "ballast": 40, "restrictor": 10}]


def _row(car_id, model, position=0, best=0, team=""):
    return {"CarInfo": {"CarID": car_id, "CarModel": model, "TeamName": team}, "Position": position, "Cars": {model: {"BestLap": best}}}


def test_class_position_counts_inside_the_class_and_overall_stays():
    lb = {"ConnectedDrivers": [_row(0, "bmw", 1), _row(1, "audi", 2), _row(2, "audi", 3), _row(3, "bmw", 4)], "DisconnectedDrivers": []}
    classes.decorate(lb, CLASSES, [{"TEAM": "Rojo"}, {"TEAM": "Azul"}, {}, {"TEAM": "Verde"}])
    got = [(e["Position"], e["Class"], e["ClassPosition"], e["CarInfo"]["TeamName"]) for e in lb["ConnectedDrivers"]]
    assert got == [(1, "HYPER", 1, "Rojo"), (2, "GT3", 1, "Azul"), (3, "GT3", 2, ""), (4, "HYPER", 2, "Verde")]
    assert [c["name"] for c in lb["Classes"]] == ["HYPER", "GT3"]


def test_without_a_race_place_the_class_is_ranked_by_best_lap():
    lb = {"ConnectedDrivers": [_row(0, "audi", 0, 90_000), _row(1, "audi", 0, 80_000), _row(2, "audi", 0, 0)], "DisconnectedDrivers": []}
    classes.decorate(lb, CLASSES, None)
    assert [e.get("ClassPosition") for e in lb["ConnectedDrivers"]] == [2, 1, None]   # a car with no lap has no place yet


def test_a_session_without_classes_changes_nothing_but_the_team():
    lb = {"ConnectedDrivers": [_row(0, "bmw", 1)], "DisconnectedDrivers": []}
    classes.decorate(lb, None, [{"TEAM": "Rojo"}])
    e = lb["ConnectedDrivers"][0]
    assert "Class" not in e and "ClassPosition" not in e and "Classes" not in lb and e["CarInfo"]["TeamName"] == "Rojo"


def test_class_balance_goes_to_the_entry_list_below_the_slots_own_value():
    _install()
    sid = _server()
    entries = [{"model": "bmw"}, {"model": "audi"}, {"model": "audi", "ballast": 5}, {"model": "audi", "spectator": True}]
    r = api.post(f"{V}/servers/{sid}/apply", json={**FORM, "cars": [], "entries": entries, "classes": CLASSES, "ballast": 20})
    e = r.json()["entry_list"]
    assert [(x["BALLAST"], x["RESTRICTOR"]) for x in e] == [(20, 0), (40, 10), (5, 10), (0, 0)]   # class > general; the slot's own wins; a spectator is not weighed


def test_a_model_in_two_classes_is_refused():
    _install()
    sid = _server()
    bad = CLASSES + [{"name": "X", "models": ["bmw"]}]
    assert api.post(f"{V}/servers/{sid}/apply", json={**FORM, "classes": bad}).status_code == 422


def test_a_track_cannot_hold_more_cars_than_its_pit_boxes():
    _install()
    ui = content._tracks_dir() / "spa" / "ui" / "ui_track.json"
    _touch(ui, json.dumps({"name": "Spa", "pitboxes": "3"}))
    try:
        assert content.pitboxes("spa") == 3 and content.pitboxes("../spa") is None
        ui.write_text("[1, 2]")
        assert content.pitboxes("spa") is None   # valid JSON that is not an object: no cap, no crash
        ui.write_text(json.dumps({"pitboxes": "3"}))
        assert {t["track"]: t for t in api.get(f"{V}/content/tracks").json()}["spa"]["configs"][0]["pitboxes"] == 3
        sid = _server()
        r = api.post(f"{V}/servers/{sid}/apply", json={**FORM, "max_clients": 4})
        assert r.status_code == 400 and "3 pit boxes" in r.text
        assert api.post(f"{V}/servers/{sid}/apply", json={**FORM, "max_clients": 3}).status_code == 200
    finally:
        ui.unlink()
