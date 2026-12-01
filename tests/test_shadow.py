"""Anti-cheat shadow mode (app/live/shadow.py, app/setupcheck.py `declared`, the routes in app/racecontrol.py): observations only, nothing acted on."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from conftest import ADMIN
from fastapi.testclient import TestClient
from test_setupcheck import ANA, BETO, V, live  # noqa: F401  (the fixture)

from app import racecontrol, setupcheck
from app.config import settings
from app.live.shadow import Shadow
from app.main import app

api = TestClient(app, headers=ADMIN)
G1, G2 = "76561190000000011", "76561190000000012"


def _laps(sh, guid, ratio, n, gap=0.2, start=0.0, lap_s=90.0):
    """n laps of lap_s seconds of the client's clock, which runs `ratio` times as fast as ours; CAR_UPDATEs every `gap` s in between."""
    t = start
    sh.observe_lap(1, guid, int(lap_s * 1000), 0, mono=t)
    for lap in range(1, n + 1):
        end = t + lap_s / ratio
        while t + gap < end:
            t += gap
            sh.observe_update(1, guid, [t, 0, 0], [0, 0, 30], 4, 6000, 0.5, mono=t, wall=t)
        t = end
        sh.observe_lap(1, guid, int(lap_s * 1000), lap, mono=t)
    return t


def test_a_client_clock_that_runs_fast_is_odd_and_a_true_one_ok():
    sh = Shadow()
    _laps(sh, G1, 1.0, 4)
    v = sh.verdicts(now=1e9)[1]["clock"]
    assert v["status"] == "ok" and abs(v["dev_pct"]) < 0.1, v
    sh2 = Shadow()
    _laps(sh2, G1, 1.03, 4)   # (90 s of game in 87.4 s of ours: the lap it reports is 3 % longer than the time that passed)
    v2 = sh2.verdicts(now=1e9)[1]
    assert v2["clock"]["status"] == "odd" and v2["clock"]["dev_pct"] > 2.5, v2
    assert [c["kind"] for c in v2["captures"]] == ["clock"] and v2["captures"][0]["source"] == "wire", "the black box froze the trace once"


def test_a_hole_in_the_updates_or_a_skipped_lap_is_not_compared():
    sh = Shadow()
    _laps(sh, G1, 1.03, 4, gap=5.0)   # (a stalled link: no lap can be trusted)
    assert sh.verdicts(now=1e9)[1]["clock"] == {"status": "learning", "dev_pct": None, "laps": 0}
    sh2 = Shadow()
    sh2.observe_lap(1, G1, 90000, 1, mono=0.0)
    sh2.observe_lap(1, G1, 90000, 3, mono=200.0)   # (lap 2 never seen: 200 s is two laps)
    assert sh2.verdicts(now=1e9)[1]["clock"]["laps"] == 0
    sh3 = Shadow()   # (updates all lap long, then 10 s of silence before the crossing: not compared)
    t = _laps(sh3, G1, 1.0, 1)
    sh3.observe_lap(1, G1, 100000, 2, mono=t + 100.0)
    assert sh3.verdicts(now=1e9)[1]["clock"]["laps"] == 1, "only the first lap (with its updates) counts"


def test_a_new_session_restarts_the_lap_clock():
    sh = Shadow()
    sh.observe_lap(1, G1, 90000, 1, mono=0.0)
    sh.new_session()
    sh.observe_lap(1, G1, 90000, 2, mono=50.0)
    assert sh.verdicts(now=1e9)[1]["clock"]["laps"] == 0


def test_jumps_and_freezes_count_and_a_teleport_to_the_pits_does_not():
    sh = Shadow()
    t, x = 0.0, 0.0
    for _ in range(10):
        t += 0.2; x += 6
        sh.observe_update(1, G1, [x, 0, 0], [30, 0, 0], 4, 6000, 0.1, mono=t)
    t += 0.2
    sh.observe_update(1, G1, [5000, 0, 0], [0, 0, 0], 1, 900, 0.9, mono=t)   # teleported to the pits: standing still at the end
    assert sh.verdicts(now=t)[1]["signal"]["jumps"] == 0
    for _ in range(3):   # three warps at speed
        t += 0.2; x += 300
        sh.observe_update(1, G1, [x, 0, 0], [30, 0, 0], 4, 6000, 0.1, mono=t)
    v = sh.verdicts(now=t)[1]
    assert v["signal"] == {"status": "odd", "jumps": 3, "freezes": 0}, v
    for _ in range(12):   # the same position while it was doing 30 m/s: the client stopped sending
        t += 0.2
        sh.observe_update(1, G1, [x, 0, 0], [30, 0, 0], 4, 6000, 0.1, mono=t)
    assert sh.verdicts(now=t)[1]["signal"]["freezes"] == 1
    for _ in range(30):   # (still frozen, 6 s more: the same freeze)
        t += 0.2
        sh.observe_update(1, G1, [x, 0, 0], [30, 0, 0], 4, 6000, 0.1, mono=t)
    assert sh.verdicts(now=t)[1]["signal"]["freezes"] == 1, "one freeze, however long"
    sh2 = Shadow()   # (a freeze, then it says it stands still at the same place for a minute, then at speed again: the minute standing still is no freeze)
    sh2.observe_update(1, G1, [0, 0, 0], [30, 0, 0], 4, 6000, 0.1, mono=0.0)
    sh2.observe_update(1, G1, [0, 0, 0], [30, 0, 0], 4, 6000, 0.1, mono=0.2)
    sh2.observe_update(1, G1, [0, 0, 0], [0, 0, 0], 1, 900, 0.1, mono=60.0)
    sh2.observe_update(1, G1, [0, 0, 0], [30, 0, 0], 4, 6000, 0.1, mono=60.2)
    sh2.observe_update(1, G1, [0, 0, 0], [30, 0, 0], 4, 6000, 0.1, mono=60.4)
    assert sh2.verdicts(now=61)[1]["signal"]["freezes"] == 0
    sh2.observe_update(1, G1, [1, 0, 0], [30, 0, 0], 4, 6000, float("nan"), mono=60.6)
    assert sh2.captures(1, G1) == [] and sh2._cars[1].ring[-1][2] is None, "a NaN spline is kept as unknown (the black box is JSON)"
    assert sh.verdicts(now=t + 400)[1]["signal"]["status"] == "ok", "old events leave the window"


def test_a_new_driver_in_the_slot_starts_clean_and_captures_are_theirs():
    sh = Shadow()
    _laps(sh, G1, 1.03, 4)
    assert sh.captures(1, G1) and not sh.captures(1, G2)
    sh.observe_update(1, G2, [0, 0, 0], [0, 0, 0], 1, 900, 0.0, mono=1e6)
    v = sh.verdicts(now=1e6)[1]
    assert v["guid"] == G2 and v["clock"]["laps"] == 0 and v["captures"] == []
    sh.capture(1, G1, "gearing", "query")   # (the old driver's alert does not land on the new one)
    assert sh.captures(1, G2) == []
    sh.capture(1, G2, "gearing", "query"); sh.capture(1, G2, "gearing", "query")
    assert [c["kind"] for c in sh.captures(1, G2)] == ["gearing"], "once per kind"


def test_a_silent_rolling_car_is_listed_without_a_fixed_setup(monkeypatch):
    monkeypatch.setattr(setupcheck, "fixed_for", lambda sid, slot: (None, None, None))
    shadow = {5: {"guid": G1, "moving_s_ago": 3.0, "clock": {"status": "learning"}, "signal": {"status": "ok"}, "captures": []},
              6: {"guid": G2, "moving_s_ago": 300.0, "clock": {"status": "learning"}, "signal": {"status": "ok"}, "captures": []}}
    rows = {r["car_id"]: r for r in setupcheck.listing(424242, {5: {"driver_guid": G1, "driver_name": "Ana"}, 6: {"driver_guid": G2}}, {}, shadow)}
    assert rows[5]["script"] == "silent" and rows[5]["shadow"]["guid"] == G1
    assert 6 not in rows, "parked for minutes: nothing to say"


def test_what_the_game_declares_against_the_server(live):  # noqa: F811
    sid, c = live
    cfg = Path(settings.data_dir) / "instances" / str(sid) / "cfg"
    (cfg / "server_cfg.ini").write_text("[SERVER]\nABS_ALLOWED=0\nTC_ALLOWED=1\n")
    (cfg / "entry_list.ini").write_text("[CAR_3]\nMODEL=ks_bmw\nBALLAST=20\n[CAR_4]\nMODEL=ks_bmw\n")
    obs = {o["key"]: o for o in setupcheck.declared(sid, 3, {"ai": True, "abs": 2, "tc": 3, "ballast": 0.0, "restrictor": 0.0})}
    assert obs["ai"]["level"] == "odd" and obs["abs"]["level"] == "odd", obs
    assert "tc" not in obs, "TC allowed (factory): nothing to say"
    assert obs["ballast"] == {"key": "ballast", "level": "info", "reported": 0.0, "allowed": 20.0}
    assert "restrictor" not in obs
    assert setupcheck.declared(sid, 3, {}) == []

    body = {"car_id": 3, "guid": ANA, "spinners": {"CAMBER_LF": -30}, "shadow": {"ai": False, "abs": 1, "fuel": 40.5, "dmg": [0, 0, 0, 0, 0]}}
    r = api.post(f"{V}/servers/{sid}/race-control/setup-report", json=body)
    assert r.status_code == 200, r.text
    row = next(x for x in api.get(f"{V}/servers/{sid}/race-control/setup-reports").json()["cars"] if x["car_id"] == 3)
    assert row["declared"]["fuel"] == 40.5 and [o["key"] for o in row["observed"]] == ["abs"], row
    for bad in ({"hack": 1}, {"abs": 99}, {"dmg": [0] * 6}):
        assert api.post(f"{V}/servers/{sid}/race-control/setup-report", json={**body, "shadow": bad}).status_code == 422, bad
    for bad in ({"fuel": float("nan")}, {"dmg": [float("inf")]}):   # (the model, not the route: a 422 echoes its input and NaN is no JSON)
        with pytest.raises(ValidationError):
            racecontrol.ShadowIn.model_validate(bad)


def test_the_black_box_route_gives_only_the_slots_driver(live):  # noqa: F811
    sid, c = live
    _laps(c.shadow, ANA, 1.03, 4)
    c.shadow._cars[3] = c.shadow._cars.pop(1)   # (the helper drives slot 1: the fixture's Ana is in slot 3)
    got = api.get(f"{V}/servers/{sid}/race-control/blackbox/3", params={"guid": ANA}).json()["captures"]
    assert got and got[0]["kind"] == "clock" and len(got[0]["samples"][0]) == 7
    assert api.get(f"{V}/servers/{sid}/race-control/blackbox/3", params={"guid": BETO}).json() == {"captures": []}
    assert api.get(f"{V}/servers/{sid}/race-control/blackbox/3", params={"guid": "x"}).status_code == 422
