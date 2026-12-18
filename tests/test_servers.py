from conftest import ADMIN
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app, headers=ADMIN)


def test_crud_and_ini_render():
    r = client.post(
        "/api/v1/servers",
        json={
            "name": "GT3 Practice",
            "config": {
                "SERVER": {"NAME": "OPRL GT3", "MAX_CLIENTS": 24, "PICKUP_MODE_ENABLED": True},
                "PRACTICE": {"NAME": "Practice", "TIME": 60},
            },
            "entry_list": [
                {"MODEL": "ks_ferrari_488_gt3", "SKIN": "red"},
                {"MODEL": "ks_porsche_991_gt3_r", "SKIN": "blue"},
            ],
        },
    )
    assert r.status_code == 201, r.text
    s = r.json()
    sid = s["id"]
    assert s["base_port"] >= 9600
    assert s["ports"]["tcp"] == s["base_port"]
    assert s["ports"]["http"] == s["base_port"] + 1

    cfg = client.get(f"/api/v1/servers/{sid}/server_cfg.ini").text
    assert "[SERVER]" in cfg
    assert "NAME=OPRL GT3" in cfg
    assert f"TCP_PORT={s['base_port']}" in cfg
    assert "PICKUP_MODE_ENABLED=1" in cfg  # bool -> 1

    el = client.get(f"/api/v1/servers/{sid}/entry_list.ini").text
    assert "[CAR_0]" in el and "[CAR_1]" in el
    assert "MODEL=ks_ferrari_488_gt3" in el

    # distinct port block for the next server
    other = client.post("/api/v1/servers", json={"name": "B"}).json()
    assert other["base_port"] != s["base_port"]
    assert other["base_port"] % 4 == s["base_port"] % 4

    assert client.delete(f"/api/v1/servers/{sid}").status_code == 204
    assert client.get(f"/api/v1/servers/{sid}").status_code == 404


def test_start_requires_binary():
    sid = client.post("/api/v1/servers", json={"name": "NoBin"}).json()["id"]
    assert client.post(f"/api/v1/servers/{sid}/start").status_code == 400


def test_upload_raw_ini_and_list_results():
    sid = client.post("/api/v1/servers", json={"name": "RawIni"}).json()["id"]

    cfg_text = "[SERVER]\nNAME=Uploaded\nMAX_CLIENTS=10\n\n"
    r = client.put(f"/api/v1/servers/{sid}/server_cfg.ini", content=cfg_text)
    assert r.status_code == 200, r.text
    assert r.json()["config"]["SERVER"]["NAME"] == "Uploaded"

    el_text = "[CAR_0]\nMODEL=car_a\nSKIN=blue\n\n[CAR_1]\nMODEL=car_b\nSKIN=red\n\n"
    r = client.put(f"/api/v1/servers/{sid}/entry_list.ini", content=el_text)
    assert r.status_code == 200, r.text
    assert r.json()["entry_list"] == [
        {"MODEL": "car_a", "SKIN": "blue"},
        {"MODEL": "car_b", "SKIN": "red"},
    ]

    assert client.get(f"/api/v1/servers/{sid}/results").json() == []
    assert client.get(f"/api/v1/servers/{sid}/results/nope.json").status_code == 404


def test_simultaneous_creates_get_distinct_port_blocks():
    from concurrent.futures import ThreadPoolExecutor
    body = {"name": "race-ports", "config": {}, "entry_list": []}
    with ThreadPoolExecutor(8) as ex:
        rs = list(ex.map(lambda _: client.post("/api/v1/servers", json=body), range(8)))
    assert all(r.status_code == 201 for r in rs)
    ports = [r.json()["ports"]["tcp"] for r in rs]
    assert len(set(ports)) == len(ports)


def test_stop_refused_between_the_flag_and_the_saved_result(tmp_path):
    import json, os, time
    from app.results import unsaved_race_finish
    now = time.time()
    (tmp_path / "1.finish").write_text(json.dumps({"at": now - 60, "laps": 44}))
    assert unsaved_race_finish(tmp_path, now)                       # flag fell, nothing saved: stopping loses the race
    (tmp_path / "x_RACE.json").write_text("{}")
    assert not unsaved_race_finish(tmp_path, now)                   # result written after the flag
    os.utime(tmp_path / "x_RACE.json", (now - 600, now - 600))
    assert unsaved_race_finish(tmp_path, now)                       # that result is older than the flag
    assert not unsaved_race_finish(tmp_path, now + 600)             # stale marker never blocks for good
    (tmp_path / "bad.finish").write_text("{")
    (tmp_path / "future.finish").write_text(json.dumps({"at": now + 9999}))
    (tmp_path / "inf.finish").write_text('{"at": Infinity}')
    assert unsaved_race_finish(tmp_path, now)                       # a broken/future marker does not hide the real one...
    (tmp_path / "1.finish").unlink()
    assert not unsaved_race_finish(tmp_path, now)                   # ...nor blocks by itself


def test_names_and_config_text_that_could_break_a_path_or_an_ini_are_refused():
    import pytest
    from pydantic import ValidationError
    from app.schemas.servers import EntryIn, ServerIn
    for bad in ("'Mi carrera", "/a", "a/../b", "a\\b", "x\nNAME=hack", "a;b", "`cmd`", "$(x)", ".hidden", 'q"q', "a<b>"):
        with pytest.raises(ValidationError):
            ServerIn(name=bad)
    with pytest.raises(ValidationError):
        ServerIn(name="ok", config={"SERVER": {"NAME": "'x"}})
    with pytest.raises(ValidationError):
        ServerIn(name="ok", config={"SERVER": {"PASSWORD": "a\nADMIN_PASSWORD=1"}})
    assert EntryIn(model="m", driver_name="ev'il").driver_name == "ev\u2019il"   # (a person's name is cleaned, not refused)
    for bad in ("Copa:1", "Carrera.", "NUL", "aux.cup", "Аdmin", "x\u202eevil", "a\u2028b", "ab" * 41):   # a colon, a trailing dot, device names, Cyrillic, bidi/line separators, too long
        with pytest.raises(ValidationError):
            ServerIn(name=bad)
    with pytest.raises(ValidationError):
        ServerIn(name="ok", config={"SERVER": {"TRACK": "../../etc"}})
    with pytest.raises(ValidationError):
        ServerIn(name="ok", config={"SERVER": {"CARS": "ok_car;../x"}})
    with pytest.raises(ValidationError):
        ServerIn(name="ok", config={"SERVER": {"A=B;x": "1"}})
    ServerIn(name="ok", config={"SERVER": {"TRACK": "csp/3898/../imola", "CARS": "a;b_c", "NAME": "Ok 1"}})   # what the manager itself stores is accepted
    for good in ("Carrera 1", "OPR GP #3 (Imola) - R1", "Ñandú Racing", "Race_2.0, test!", "a/b", "GT4 | REDUX — 🏁"):
        ServerIn(name=good)
