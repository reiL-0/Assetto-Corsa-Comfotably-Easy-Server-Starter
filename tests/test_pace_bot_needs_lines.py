"""A session cannot name the pace bot on a layout that has no AI lines kept: the apply is refused (409) and says to install the track again; the catalogue tells the panel which layouts have them;
a scheduled event (held) goes without a pace car instead of failing to start."""
import shutil

from conftest import ADMIN
from fastapi.testclient import TestClient

from app import content, pitentry
from app.config import settings
from app.main import app
from app.schemas.servers import SessionIn
from app.services import server_service as ss

V = "/api/v1"
api = TestClient(app, headers=ADMIN)
BASE = {"name": "Bot", "track": "botspa", "cars": ["botbmw"], "max_clients": 4, "race_laps": 3, "practice_min": 5, "restart": False}


def _setup():
    t, c = content._tracks_dir(), content._cars_dir()
    (t / "botspa" / "data").mkdir(parents=True, exist_ok=True)
    (t / "botspa" / "data" / "surfaces.ini").write_text("x")
    (c / "botbmw").mkdir(exist_ok=True)
    (c / "botbmw" / "data.acd").write_text("x")
    return api.post(f"{V}/servers", json={"name": "t"}).json()["id"]


def _no_lines(track, config=""):
    shutil.rmtree(pitentry.lines_path(track, config), ignore_errors=True)
    pitentry.boxes_path(track, config).unlink(missing_ok=True)


def _keep_lines(track, config="", boxes=True):
    if boxes:
        p = pitentry.boxes_path(track, config)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"0": [0, 0, 0]}')
    d = pitentry.lines_path(track, config)
    d.mkdir(parents=True, exist_ok=True)
    for f in pitentry.LINES:
        (d / f).write_bytes(b"x")
    (d / pitentry.ON_ROAD).touch()


def test_the_bot_is_refused_without_lines_and_allowed_with_them():
    sid = _setup()
    _no_lines("botspa")
    r = api.post(f"{V}/servers/{sid}/apply", json={**BASE, "pace_source": "bot"})
    assert r.status_code == 409 and "upload the track again" in r.json()["detail"], r.text
    assert api.post(f"{V}/servers/{sid}/apply", json={**BASE, "pace_source": "real"}).status_code == 200, "a real driver or nobody never needs the lines"
    assert api.post(f"{V}/servers/{sid}/apply", json={**BASE, "pace_source": "off"}).status_code == 200
    _keep_lines("botspa")
    r = api.post(f"{V}/servers/{sid}/apply", json={**BASE, "pace_source": "bot"})
    assert r.status_code == 200, r.text


def test_the_catalogue_says_which_layouts_have_lines():
    _setup()
    _no_lines("botspa")
    tr = {t["track"]: t for t in content.list_tracks()}["botspa"]
    assert tr["base_ai_lines"] is False
    _keep_lines("botspa")
    assert {t["track"]: t for t in content.list_tracks()}["botspa"]["base_ai_lines"] is True
    (pitentry.lines_path("botspa", "") / "pit_lane.ai").unlink()
    assert {t["track"]: t for t in content.list_tracks()}["botspa"]["base_ai_lines"] is False, "one line alone is no pair"


def test_a_scheduled_session_goes_without_pace_car_instead_of_failing():
    body = SessionIn(**{**BASE, "track": "nolines", "pace_source": "bot"})
    assert ss.check_pace_lines(body, held=True).pace_source == "off"
    try:
        ss.check_pace_lines(body, held=False)
        assert False, "an admin's apply must be refused"
    except ss.ServerError as e:
        assert e.status == 409


def test_a_layout_counts_on_its_own_lines_not_the_tracks():
    sid = _setup()
    _no_lines("botspa"); _no_lines("botspa", "gp")
    (content._tracks_dir() / "botspa" / "gp" / "data").mkdir(parents=True, exist_ok=True)
    (content._tracks_dir() / "botspa" / "gp" / "data" / "surfaces.ini").write_text("x")
    _keep_lines("botspa", "gp")   # only the layout has them
    tr = {t["track"]: t for t in content.list_tracks()}["botspa"]
    assert tr["base_ai_lines"] is False and {c["config"]: c["ai_lines"] for c in tr["configs"] if c["config"]} == {"gp": True}
    ok = api.post(f"{V}/servers/{sid}/apply", json={**BASE, "track_config": "gp", "pace_source": "bot"})
    assert ok.status_code == 200, ok.text
    assert api.post(f"{V}/servers/{sid}/apply", json={**BASE, "track_config": "", "pace_source": "bot"}).status_code in (400, 409), "the base has no lines (or needs a layout): never accepted"


def test_a_raw_config_edit_cannot_move_a_bot_session_to_a_track_without_lines():
    sid = _setup()
    _keep_lines("botspa")
    assert api.post(f"{V}/servers/{sid}/apply", json={**BASE, "pace_source": "bot"}).status_code == 200
    srv = api.get(f"{V}/servers/{sid}").json()
    other = {**srv["config"], "SERVER": {**srv["config"]["SERVER"], "TRACK": "nolinesatall", "CONFIG_TRACK": ""}}
    r = api.patch(f"{V}/servers/{sid}", json={"name": srv["name"], "config": other, "entry_list": srv["entry_list"]})
    assert r.status_code == 409 and "upload the track again" in r.json()["detail"], r.text
    same = {**srv["config"]}
    assert api.patch(f"{V}/servers/{sid}", json={"name": srv["name"], "config": same, "entry_list": srv["entry_list"]}).status_code == 200


def test_a_scheduled_apply_stores_the_session_without_the_bot():
    import asyncio
    from sqlmodel import Session
    from app.db import engine
    from app.models import Server
    sid = _setup()
    _no_lines("botspa")
    with Session(engine) as sess:
        srv = sess.get(Server, sid)
        body = SessionIn(**{**BASE, "pace_source": "bot"})
        asyncio.run(ss.apply(sess, srv, body, held=True))
        sess.refresh(srv)
        assert srv.session["pace_source"] == "off", srv.session.get("pace_source")


def test_lines_without_pit_boxes_are_not_enough():
    sid = _setup()
    _no_lines("botspa")
    _keep_lines("botspa", boxes=False)
    assert {t["track"]: t for t in content.list_tracks()}["botspa"]["base_ai_lines"] is False
    r = api.post(f"{V}/servers/{sid}/apply", json={**BASE, "pace_source": "bot"})
    assert r.status_code == 409 and "upload the track again" in r.json()["detail"], r.text


def test_the_boxes_come_from_the_kn5_of_each_layout_and_a_new_upload_replaces_them(tmp_path):
    import json
    import struct

    def name(s):
        return struct.pack("<i", len(s)) + s.encode()

    def dummy(n, pos, children=b"", count=0):
        m = [1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0, 0, pos[0], pos[1], pos[2], 1.0]
        return struct.pack("<i", 1) + name(n) + struct.pack("<i", count) + b"\x01" + struct.pack("<16f", *m) + children

    top = tmp_path / "boxtrack"
    for lay in ("gp", "bad"):
        (top / lay / "data").mkdir(parents=True)
    (top / "gp.kn5").write_bytes(b"sc6969" + struct.pack("<iiii", 6, 0, 0, 0) + dummy("root", (0, 0, 0), dummy("AC_PIT_3", (1, 2, 3)), 1))
    (top / "models_gp.ini").write_text("[MODEL_0]\nFILE=gp.kn5\nPOSITION=10,0,0\n")
    (top / "bad.kn5").write_bytes(b"not a model")
    (top / "models_bad.ini").write_text("[MODEL_0]\nFILE=bad.kn5\n")
    boxes = pitentry.boxes_of(top)
    assert boxes == {"gp": {"3": [11.0, 2.0, 3.0]}}, boxes
    pitentry.commit_boxes(boxes, "boxtrack")
    assert json.loads(pitentry.boxes_path("boxtrack", "gp").read_text()) == boxes["gp"]
    pitentry.commit_boxes({}, "boxtrack")
    assert not pitentry.boxes_path("boxtrack", "gp").exists(), "boxes of an older upload do not stay"


def test_apply_adds_the_pace_cars_slot_and_says_when_none_is_left(monkeypatch):
    sid, pace = _setup(), "76561198000000099"
    r = api.post(f"{V}/servers/{sid}/apply", json={**BASE, "pace_source": "real", "pace_steam_id": pace})
    assert r.status_code == 200, r.text
    s = api.get(f"{V}/servers/{sid}").json()
    assert s["config"]["SERVER"]["MAX_CLIENTS"] == 5 and [e.get("GUID") for e in s["entry_list"]][-1] == pace
    monkeypatch.setattr(content, "pitboxes", lambda *a: 1)
    full = {**BASE, "max_clients": 1, "entries": [{"model": "botbmw", "guid": "76561198000000011"}], "pace_source": "real", "pace_steam_id": pace}
    r = api.post(f"{V}/servers/{sid}/apply", json=full)
    assert r.status_code == 400 and "pace car" in r.json()["detail"], r.text
    assert len(api.get(f"{V}/servers/{sid}").json()["entry_list"]) == 5, "a refused apply changes nothing"


def test_lines_not_put_on_the_road_do_not_enable_the_bot():
    sid = _setup()
    _keep_lines("botspa")
    (pitentry.lines_path("botspa", "") / pitentry.ON_ROAD).unlink()
    r = api.post(f"{V}/servers/{sid}/apply", json={**BASE, "pace_source": "bot"})
    assert r.status_code == 409 and "upload the track again" in r.json()["detail"], r.text


def test_the_default_bot_never_refuses_a_full_grid(monkeypatch):
    sid = _setup()
    _keep_lines("botspa")
    monkeypatch.setattr(settings, "pace_bot_steam_id", "76561198000000100")
    r = api.post(f"{V}/servers/{sid}/apply", json=BASE)
    s = api.get(f"{V}/servers/{sid}").json()
    assert r.status_code == 200 and s["session"]["pace_source"] == "bot" and s["entry_list"][-1]["GUID"] == "76561198000000100", r.text
    monkeypatch.setattr(content, "pitboxes", lambda *a: 1)
    full = {**BASE, "max_clients": 1, "entries": [{"model": "botbmw", "guid": "76561198000000011"}]}
    r = api.post(f"{V}/servers/{sid}/apply", json=full)
    s = api.get(f"{V}/servers/{sid}").json()
    assert r.status_code == 200 and s["session"]["pace_source"] == "real" and len(s["entry_list"]) == 1, r.text
