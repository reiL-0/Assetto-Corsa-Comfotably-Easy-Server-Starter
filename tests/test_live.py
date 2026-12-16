import io
import zipfile

from conftest import ADMIN
from fastapi.testclient import TestClient

from app import content, supervisor
from app.live import acsp
from app.live.board import LiveBoard
from app.main import app

V = "/api/v1"
SESSION = {
    "type": "new_session", "server_name": "OPR test", "track": "magione", "track_config": "", "name": "Practice",
    "session_type": 1, "time_min": 10, "laps": 0, "ambient_temp": 17, "road_temp": 22, "elapsed_ms": 1000,
}


def _conn(car, name, guid):
    return {"type": "new_connection", "car_id": car, "driver_name": name, "driver_guid": guid,
            "car_model": "bmw_m3_e30", "car_skin": "red"}


def _board():
    b = LiveBoard()
    for e in (SESSION, _conn(0, "Ana", "111"), _conn(1, "Beto", "222")):
        b.apply(e, now=100.0)
    return b


def test_leaderboard_has_what_the_site_reads():
    b = _board()
    b.apply({"type": "car_update", "car_id": 0, "pos": [1.0, 2.0, 3.0], "velocity": [10.0, 0.0, 0.0],
             "gear": 3, "rpm": 5000, "spline_pos": 0.5}, now=101.25)
    b.apply({"type": "lap_completed", "car_id": 0, "laptime_ms": 91000, "cuts": 0, "grip_level": 1.0,
             "leaderboard": [{"car_id": 0, "laptime_ms": 91000, "laps": 1, "has_completed": False},
                             {"car_id": 1, "laptime_ms": 4294967295, "laps": 0, "has_completed": False}]})
    lb = b.leaderboard(now=102.0)
    assert (lb["Track"], lb["Name"], lb["Type"], lb["Time"]) == ("magione", "Practice", 1, 10)
    assert lb["ElapsedMilliseconds"] == 3000  # 1000 at the session start + 2 s since it arrived
    ana, beto = lb["ConnectedDrivers"]
    assert ana["CarInfo"]["DriverName"] == "Ana" and ana["CarInfo"]["DriverGUID"] == "111"
    car = ana["Cars"]["bmw_m3_e30"]
    assert car["BestLap"] == 91000 * 1_000_000 and car["LastLap"] == 91000 * 1_000_000 and car["NumLaps"] == 1
    assert car["TopSpeedBestLap"] == 36  # 10 m/s
    assert ana["LastPos"] == {"X": 1.0, "Y": 2.0, "Z": 3.0} and ana["NormalisedSplinePos"] == 0.5
    assert ana["LastPosAt"] == 101.25, "when that position came in (the live map times it by this, not by when the board was read)"
    assert "LastPosAt" not in beto, "no position yet: no time either"
    assert beto["Cars"]["bmw_m3_e30"]["BestLap"] == 0  # the server's "no lap yet" sentinel is not a time


def test_disconnected_stay_listed_until_the_next_session():
    b = _board()
    b.apply({"type": "connection_closed", "car_id": 1, "driver_name": "Beto", "driver_guid": "222",
             "car_model": "bmw_m3_e30", "car_skin": "red"})
    lb = b.leaderboard()
    assert [e["CarInfo"]["DriverName"] for e in lb["DisconnectedDrivers"]] == ["Beto"]
    b.apply(SESSION)  # new session: only whoever is connected carries over, with a clean table
    assert b.leaderboard()["DisconnectedDrivers"] == []


def test_race_positions_by_laps_then_time():
    b = LiveBoard()
    for e in ({**SESSION, "session_type": 3}, _conn(0, "Ana", "111"), _conn(1, "Beto", "222")):
        b.apply(e)
    for car, ms in ((0, 95000), (1, 90000), (1, 90000), (0, 95000)):
        b.apply({"type": "lap_completed", "car_id": car, "laptime_ms": ms, "cuts": 0, "grip_level": 1.0, "leaderboard": []})
    pos = {e["CarInfo"]["DriverName"]: e["Position"] for e in b.leaderboard()["ConnectedDrivers"]}
    assert pos == {"Beto": 1, "Ana": 2}  # same laps: less total time wins


class _Inst:
    running = True
    director = None   # (a real Instance always has the attribute)

    def __init__(self, client):
        self.acsp = client


def test_leaderboard_route_is_public_and_409_when_stopped():
    api = TestClient(app)  # no token on purpose: the site's proxy and the telemetry backend send none
    url = f"{V}/servers/71/acsm/api/live-timings/leaderboard.json"
    assert api.get(url).status_code == 409
    c = acsp.ACSPClient(71)
    c.board = _board()
    supervisor._instances[71] = _Inst(c)
    try:
        r = api.get(url)
        assert r.status_code == 200 and r.json()["ConnectedDrivers"][0]["CarInfo"]["DriverName"] == "Ana"
    finally:
        supervisor._instances.pop(71)


def test_kept_laps_of_a_sleeping_server_are_served_without_it_running():
    from app import practicekeep
    api = TestClient(app)
    url = f"{V}/servers/72/acsm/api/live-timings/kept.json"
    assert api.get(url).json() == {"DisconnectedDrivers": []}   # nothing kept: an empty list, not an error
    b = _board()
    b.apply({"type": "lap_completed", "car_id": 0, "laptime_ms": 91000, "cuts": 0, "grip_level": 1.0, "leaderboard": [{"car_id": 0, "laptime_ms": 91000, "laps": 1, "has_completed": False}]})
    practicekeep.save(72, b, 0.9)
    try:
        rows = api.get(url).json()["DisconnectedDrivers"]
        assert rows and rows[0]["CarInfo"]["DriverName"] == "Ana" and rows[0]["Cars"][rows[0]["CarInfo"]["CarModel"]]["BestLap"] > 0, rows
    finally:
        practicekeep.clear(72)


def test_map_files_come_from_the_servers_content_and_cannot_escape_it():
    tracks = content._tracks_dir()
    (tracks / "magione" / "data").mkdir(parents=True, exist_ok=True)
    (tracks / "magione" / "map.png").write_bytes(b"\x89PNG-fake")
    (tracks / "magione" / "data" / "map.ini").write_text("[PARAMETERS]\nSCALE_FACTOR=1\n")
    (tracks / "spa" / "2022" / "data").mkdir(parents=True, exist_ok=True)
    (tracks / "spa" / "2022" / "map.png").write_bytes(b"\x89PNG-fake2")
    api = TestClient(app)
    base = f"{V}/servers/1/acsm/content/tracks"
    assert api.get(f"{base}/magione/map.png").content == b"\x89PNG-fake"
    assert "SCALE_FACTOR" in api.get(f"{base}/magione/data/map.ini").text
    assert api.get(f"{base}/spa/2022/map.png").status_code == 200
    assert api.get(f"{base}/nope/map.png").status_code == 404
    assert api.get(f"{base}/magione/data/map.png").status_code == 404
    # a decoy one level above tracks/: no spelling of "go up" may ever deliver it
    (tracks.parent / "map.png").write_bytes(b"OUTSIDE-TRACKS")
    for evil in ("..%2f..%2fetc/map.png", "..%2fmagione/map.png", "magione/..%2f../map.png", "..%5c..%5cmap.png"):
        r = api.get(f"{base}/{evil}")
        assert b"OUTSIDE-TRACKS" not in r.content and r.headers["content-type"] != "image/png", evil
    assert api.get(f"{base}/..%2fmagione/map.png").status_code == 404


def _zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_track_upload_lands_in_the_servers_content_and_rejects_bad_archives():
    api = TestClient(app, headers=ADMIN)
    ok = _zip({"mytrack/data/map.ini": b"[PARAMETERS]", "mytrack/ui/outline.png": b"png"})
    r = api.post(f"{V}/content/tracks", files={"file": ("mytrack.zip", ok)})
    assert r.status_code == 201 and r.json()["track"] == "mytrack"
    assert (content._tracks_dir() / "mytrack" / "data" / "map.ini").exists()
    two_roots = _zip({"a/x": b"1", "b/y": b"2"})
    assert api.post(f"{V}/content/tracks", files={"file": ("t.zip", two_roots)}).status_code == 400
    evil = _zip({"mytrack/../../evil": b"x"})
    assert api.post(f"{V}/content/tracks", files={"file": ("t.zip", evil)}).status_code == 400
    assert api.post(f"{V}/content/tracks", files={"file": ("t.txt", b"not an archive")}).status_code == 400


def test_track_import_from_the_inbox():
    api = TestClient(app, headers=ADMIN)
    assert api.post(f"{V}/content/tracks/import", json={"file": "missing.zip"}).status_code == 404
    assert api.post(f"{V}/content/tracks/import", json={"file": "../x.zip"}).status_code == 400
    (content.inbox_dir() / "big.zip").write_bytes(_zip({"inboxtrack/data/surfaces.ini": b"x"}))
    r = api.post(f"{V}/content/tracks/import", json={"file": "big.zip"})
    assert r.status_code == 201 and r.json()["track"] == "inboxtrack"
    assert (content._tracks_dir() / "inboxtrack" / "data" / "surfaces.ini").exists()
    assert TestClient(app).post(f"{V}/content/tracks/import", json={"file": "big.zip"}).status_code == 401  # admin only


def test_car_info_after_reattaching_fills_the_table_without_counting_a_join(monkeypatch):
    from app import metrics
    joins = []
    monkeypatch.setattr(metrics, "log", lambda *a, **k: joins.append(a[1]))
    c = acsp.ACSPClient(72)
    c._apply({"type": "car_info", "car_id": 3, "is_connected": True, "car_model": "bmw", "car_skin": "s", "driver_name": "Ana",
              "driver_team": "", "driver_guid": "76561198000000001"})
    c._apply({"type": "car_info", "car_id": 4, "is_connected": False, "car_model": "bmw", "car_skin": "", "driver_name": "",
              "driver_team": "", "driver_guid": ""})
    assert [d.name for d in c.board.drivers if d.connected] == ["Ana"] and list(c.cars) == [3] and "join" not in joins



def test_a_car_that_acserver_dropped_without_saying_so_is_closed_by_the_slot_question(monkeypatch):
    """A kick for a wrong checksum sends NEW_CONNECTION and never CONNECTION_CLOSED: the empty-slot answer to the periodic question must close the car (table, board and leave metric)."""
    from app import metrics
    seen = []
    monkeypatch.setattr(metrics, "log", lambda *a, **k: seen.append(a[1]))
    c = acsp.ACSPClient(73)
    c._apply({"type": "new_connection", "car_id": 5, "car_model": "bmw", "car_skin": "s", "driver_name": "Bea", "driver_team": "", "driver_guid": "76561198000000002"})
    assert list(c.cars) == [5]
    c._apply({"type": "car_info", "car_id": 5, "is_connected": True, "car_model": "bmw", "car_skin": "s", "driver_name": "Bea", "driver_team": "", "driver_guid": "76561198000000002"})
    assert list(c.cars) == [5], "still there: the answer says so"
    empty = {"type": "car_info", "car_id": 5, "is_connected": False, "car_model": "", "car_skin": "", "driver_name": "", "driver_team": "", "driver_guid": ""}
    c._apply(empty)
    assert list(c.cars) == [5], "nobody asked (no sweep): an answer alone closes nobody"
    c._asked[5] = "76561198000000002"   # what `sweep` does before asking
    c._apply(empty)
    assert not c.cars and not [d for d in c.board.drivers if d.connected]
    # a late empty answer must not close the driver who has just taken the slot
    c._asked[5] = "76561198000000002"
    c._apply({"type": "new_connection", "car_id": 5, "car_model": "bmw", "car_skin": "s", "driver_name": "Cris", "driver_team": "", "driver_guid": "76561198000000003"})
    c._apply(empty)
    assert list(c.cars) == [5] and c.cars[5]["driver_name"] == "Cris"
    c._apply({"type": "car_info", "car_id": 6, "is_connected": False, "car_model": "", "car_skin": "", "driver_name": "", "driver_team": "", "driver_guid": ""})   # an empty slot we never had: nothing happens


def test_ban_and_kick_by_steam_id(monkeypatch):
    from conftest import ADMIN
    from fastapi.testclient import TestClient
    from app import bans, supervisor
    from app.live import acsp as acsp_mod
    from app.main import app
    api = TestClient(app, headers=ADMIN)
    sent = []

    class FakeAcsp:
        cars = {3: {"driver_guid": "76561198000000009"}, 4: {"driver_guid": "76561198000000010"}}
        send = staticmethod(sent.append)

    class FakeInst:
        acsp = FakeAcsp()
    monkeypatch.setattr(supervisor, "live", lambda: [FakeInst()])
    assert api.post("/api/v1/players/76561198000000009/kick").json() == {"kicked": 1} and sent == [acsp_mod.encode_kick_user(3)]
    assert api.post("/api/v1/players/abc/kick").status_code == 422
    assert not bans.is_banned("76561198000000010")
    r = api.post("/api/v1/bans", json={"guid": "76561198000000010", "name": "Troll", "reason": "Choca a propósito"})
    assert r.status_code == 201 and r.json() == {"banned": True, "kicked": 1} and bans.is_banned("76561198000000010")
    assert [b["guid"] for b in api.get("/api/v1/bans").json()] == ["76561198000000010"]
    assert api.post("/api/v1/bans", json={"guid": "1", "reason": "x"}).status_code == 422
    assert api.delete("/api/v1/bans/76561198000000010").status_code == 204 and not bans.is_banned("76561198000000010")
    assert api.delete("/api/v1/bans/76561198000000010").status_code == 404


def test_a_banned_player_is_kicked_when_connecting():
    from sqlmodel import Session
    from app.db import engine
    from app.live import acsp as acsp_mod
    from app.models import Ban
    with Session(engine) as s:
        s.merge(Ban(guid="76561198000000077", reason="test"))
        s.commit()
    c, sent = acsp_mod.ACSPClient(88907), []
    c.send = sent.append
    c._apply({"type": "new_connection", "car_id": 5, "driver_name": "Troll", "driver_guid": "76561198000000077", "car_model": "bmw", "car_skin": "red"})
    c._apply({"type": "new_connection", "car_id": 6, "driver_name": "Ana", "driver_guid": "76561198000000078", "car_model": "bmw", "car_skin": "red"})
    assert sent == [acsp_mod.encode_kick_user(5)]


LOG = """Looking for available slot by name for GUID 76561199225182067 emka_bmw
Dispatching TCP message to emka_bmw (0) [C.JASSO []]
Looking for available slot by name for GUID 76561198404723781 emka_bmw
Dispatching TCP message to emka_bmw (1) [15 | Rafael.poma []]
SENDING session name : Qualify
SENDING session index : 0
SENDING session type : 2
SENDING session time : 15
SENDING session laps : 0
LAP WITH CUTS:C.JASSO, 8 cuts, laptime 328740
SendLapCompletedMessage
1) C.JASSO BEST: 1:31:250 TOTAL: 3:05:100 Laps:2 SesID:0 HasFinished:false
2) 15 | Rafael.poma BEST: 16666:39:999 TOTAL: 0:00:000 Laps:0 SesID:1 HasFinished:false
3)  BEST: 16666:39:999 TOTAL: 0:00:000 Laps:0 SesID:2 HasFinished:false
Some other line
""".splitlines()


def test_leaderboard_is_read_from_the_server_log():
    from app.live.logboard import LogBoard
    lb = LogBoard()
    for line in LOG:
        lb.feed(line)
    out = lb.board.leaderboard()
    assert out["Name"] == "Qualify" and out["Type"] == 2 and out["Time"] == 15
    a, b = out["ConnectedDrivers"]
    assert (a["CarInfo"]["DriverName"], a["CarInfo"]["DriverGUID"], a["CarInfo"]["CarModel"]) == ("C.JASSO", "76561199225182067", "emka_bmw")
    assert a["Cars"]["emka_bmw"]["BestLap"] == 91250 * 1_000_000 and a["TotalNumLaps"] == 2 and a["Cars"]["emka_bmw"]["TotalLapTime"] == 185100 * 1_000_000
    assert b["Cars"]["emka_bmw"]["BestLap"] == 0 and b["CarInfo"]["DriverGUID"] == "76561198404723781"   # "no lap yet" is not a time
    lb.feed("NextSession")   # a new session: everybody back to zero, still connected
    assert lb.board.leaderboard()["ConnectedDrivers"][0]["TotalNumLaps"] == 0
    lb.feed("SendLapCompletedMessage")
    lb.feed("1) C.JASSO BEST: 1:30:000 TOTAL: 1:30:000 Laps:1 SesID:0 HasFinished:false")   # 15 | Rafael.poma left: not in the block any more
    lb.feed("x")
    names = [d["CarInfo"]["DriverName"] for d in lb.board.leaderboard()["ConnectedDrivers"]]
    assert names == ["C.JASSO"]


def test_live_sector_splits_computed_and_serialized():
    b = _board()
    t, s = 0.0, 0.98
    b.apply({"type": "car_update", "car_id": 0, "pos": [0, 0, 0], "velocity": [20, 0, 0], "gear": 3, "rpm": 5000, "spline_pos": s}, now=t)
    # Start line wrap-around (0.98 -> 0.02)
    t += 0.2
    s = 0.02
    b.apply({"type": "car_update", "car_id": 0, "pos": [0, 0, 0], "velocity": [20, 0, 0], "gear": 3, "rpm": 5000, "spline_pos": s}, now=t)
    # Drive across Sector 1 boundary (1/3) and Sector 2 boundary (2/3)
    while s < 0.99:
        t += 0.2
        s = min(0.99, s + 0.02)
        b.apply({"type": "car_update", "car_id": 0, "pos": [0, 0, 0], "velocity": [20, 0, 0], "gear": 3, "rpm": 5000, "spline_pos": s}, now=t)
    # Finish line wrap-around (0.99 -> 0.02)
    t += 0.2
    s = 0.02
    b.apply({"type": "car_update", "car_id": 0, "pos": [0, 0, 0], "velocity": [20, 0, 0], "gear": 3, "rpm": 5000, "spline_pos": s}, now=t)

    # acServer emits lap_completed with official laptime (e.g. 10200 ms)
    official_ms = round(t * 1000)
    b.apply({"type": "lap_completed", "car_id": 0, "laptime_ms": official_ms, "cuts": 0, "grip_level": 1.0,
             "leaderboard": [{"car_id": 0, "laptime_ms": official_ms, "laps": 1, "has_completed": False}]})

    lb = b.leaderboard()
    ana = lb["ConnectedDrivers"][0]
    car = ana["Cars"]["bmw_m3_e30"]
    splits = car["BestLapSplits"]
    assert "0" in splits and "1" in splits and "2" in splits
    s1_ns = splits["0"]["SplitTime"]
    s2_ns = splits["1"]["SplitTime"]
    s3_ns = splits["2"]["SplitTime"]
    assert s1_ns > 0 and s2_ns > 0 and s3_ns > 0
    assert s1_ns + s2_ns + s3_ns == official_ms * 1_000_000
    assert car["BestLap"] == official_ms * 1_000_000
    assert splits["0"]["Cuts"] == 0
    assert b._by_car(0).last_splits == [s1_ns // 1_000_000, s2_ns // 1_000_000, s3_ns // 1_000_000]   # what the track record keeps with the lap




def test_potential_lap_is_the_sum_of_the_best_sector_of_each_valid_lap():
    NS = 1_000_000
    b = _board()
    def lap(ms, r1, r2, cuts=0):   # pending = what the sector tracker leaves at the line: the share of S1 and S2
        b._sector_track[0] = {"pending": (r1, r2)}
        b.apply({"type": "lap_completed", "car_id": 0, "laptime_ms": ms, "cuts": cuts, "grip_level": 1.0,
                 "leaderboard": [{"car_id": 0, "laptime_ms": ms, "laps": 1, "has_completed": False}]})
    car = lambda: b.leaderboard()["ConnectedDrivers"][0]["Cars"]["bmw_m3_e30"]
    lap(100_000, 0.30, 0.40)   # 30 / 40 / 30 s
    assert car()["PotentialLap"] == 100_000 * NS
    lap(101_000, 0.28, 0.41)   # S1 28.28, S2 41.41, S3 31.31 s: only S1 is better
    assert car()["PotentialLap"] == (28_280 + 40_000 + 30_000) * NS
    lap(90_000, 0.20, 0.40, cuts=1)   # a lap with cuts gives no sector
    assert car()["PotentialLap"] == (28_280 + 40_000 + 30_000) * NS


def test_the_sweep_question_every_10_s_does_not_wipe_the_sectors_or_the_invalid_lap():
    # 2026-11-26: every SWEEP_S the manager asks acServer about each car; the answer comes back as a new_connection of the SAME driver and used to wipe his
    # sector tracking (and the lap ruled invalid): no lap longer than 10 s ever got its sectors (0 of 77 records in OPR, 0 of 52 in Grid Racing).
    b, t = LiveBoard(), 1000.0
    b.apply(_conn(1, "Ana", "7656"), t)
    lap_s, last = 100.0, []
    for lap in range(3):
        start = t
        while True:
            t += 0.2
            frac = (t - start) / lap_s
            if int((t - 1000.0) * 5) % 50 == 0:   # the sweep's answer, every 10 s
                b.apply({**_conn(1, "Ana", "7656"), "answer": True}, t)
            if frac >= 1.0:
                b.apply({"type": "lap_completed", "car_id": 1, "laptime_ms": 100000, "cuts": 0, "leaderboard": []}, t)
                b.apply({"type": "car_update", "car_id": 1, "pos": [0, 0, 0], "spline_pos": frac - 1.0, "velocity": [50, 0, 0]}, t)
                last.append(b._by_car(1).last_splits)
                break
            b.apply({"type": "car_update", "car_id": 1, "pos": [0, 0, 0], "spline_pos": frac, "velocity": [50, 0, 0]}, t)
    assert last[0] is None and last[1] == last[2] == [33333, 33333, 33334], last   # (the first lap has no start crossing; the next ones have their sectors)
    b._lap_invalid[1] = object()
    b.apply({**_conn(1, "Ana", "7656"), "answer": True}, t)
    assert 1 in b._lap_invalid and 1 in b._sector_track, "the same driver asked about: his invalid lap stays invalid, his sectors go on"
    b.apply(_conn(1, "Ana", "7656"), t)   # a REAL connection of the same driver (back after a kick acServer did not announce): nothing of before
    assert 1 not in b._lap_invalid and 1 not in b._sector_track, "a real reconnection starts from nothing"
    b._lap_invalid[1] = object()
    b.apply({**_conn(1, "Bea", "7657"), "answer": True}, t)
    assert 1 not in b._lap_invalid, "an answer that finds another driver in the slot starts from nothing"
    b.apply({"type": "connection_closed", "car_id": 1, "driver_guid": "7657"}, t)
    b.apply({**_conn(1, "Bea", "7657"), "answer": True}, t)
    assert 1 not in b._sector_track, "after a CONNECTION_CLOSED nobody is «still there»"


def test_the_sweep_answer_through_the_client_keeps_the_sectors_of_the_driver_still_there():
    c = acsp.ACSPClient(73)
    c._apply({"type": "new_connection", "car_id": 2, "driver_name": "Ana", "driver_guid": "76561198000000009", "car_model": "bmw", "car_skin": "s"})
    c._apply({"type": "car_update", "car_id": 2, "pos": [0, 0, 0], "spline_pos": 0.1, "velocity": [50, 0, 0], "gear": 3, "rpm": 5000})
    assert 2 in c.board._sector_track
    c._apply({"type": "car_info", "car_id": 2, "is_connected": True, "car_model": "bmw", "car_skin": "s", "driver_name": "Ana", "driver_team": "", "driver_guid": "76561198000000009"})
    assert 2 in c.board._sector_track, "acServer's answer to the 10 s question is not a new connection"


def test_the_periodic_car_info_answer_keeps_the_position_and_speed_of_the_last_update():
    """The 10 s sweep asks about every car: its answer replaced the entry and wiped pos / velocity, so the slow-car timer (which needs the car in `speeds`) restarted at each sweep."""
    c = acsp.ACSPClient(74)
    info = {"type": "car_info", "car_id": 3, "is_connected": True, "car_model": "bmw", "car_skin": "s", "driver_name": "Ana", "driver_team": "", "driver_guid": "76561198000000001"}
    c._apply(info)
    c.cars[3]["pos"], c.cars[3]["velocity"] = [1.0, 0.0, 2.0], [0.0, 0.0, 3.0]
    c._apply(info)
    assert c.cars[3]["pos"] == [1.0, 0.0, 2.0] and c.cars[3]["velocity"] == [0.0, 0.0, 3.0]
