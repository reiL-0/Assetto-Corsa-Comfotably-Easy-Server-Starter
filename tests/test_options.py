from conftest import ADMIN
from fastapi.testclient import TestClient

from app import content
from app.main import app

V = "/api/v1"
api = TestClient(app, headers=ADMIN)
BASE = {"name": "Opts", "track": "optspa", "cars": ["optbmw"], "max_clients": 4, "race_laps": 3, "practice_min": 5}


def _setup():
    t, c = content._tracks_dir(), content._cars_dir()
    (t / "optspa" / "data").mkdir(parents=True, exist_ok=True)
    (t / "optspa" / "data" / "surfaces.ini").write_text("x")
    (c / "optbmw").mkdir(exist_ok=True)
    (c / "optbmw" / "data.acd").write_text("x")
    return api.post(f"{V}/servers", json={"name": "t"}).json()["id"]


def _apply(sid, **opts):
    return api.post(f"{V}/servers/{sid}/apply", json={**BASE, "restart": False, "options": opts})


def test_options_are_written_with_the_right_keys_and_values():
    sid = _setup()
    r = _apply(sid, sun_angle=-32, time_of_day_mult=5, abs_allowed=2, tc_allowed=0, stability_allowed=True,
               autoclutch_allowed=False, tyre_blankets_allowed=True, force_virtual_mirror=False, damage_multiplier=50,
               fuel_rate=150, tyre_wear_rate=200, allowed_tyres_out=-1, legal_tyres="SV;S;M", max_ballast_kg=120,
               start_rule=2, race_gas_penalty_disabled=True, max_contacts_per_km=3, race_over_time=240,
               result_screen_time=20, qualify_max_wait_perc=150, race_pit_window_start=10, race_pit_window_end=30,
               kick_quorum=70, voting_quorum=60, vote_duration=30, blacklist_mode=2, client_send_interval_hz=24)
    assert r.status_code == 200
    srv = r.json()["config"]["SERVER"]
    expected = {
        "SUN_ANGLE": -32, "TIME_OF_DAY_MULT": 5, "ABS_ALLOWED": 2, "TC_ALLOWED": 0, "STABILITY_ALLOWED": 1,
        "AUTOCLUTCH_ALLOWED": 0, "TYRE_BLANKETS_ALLOWED": 1, "FORCE_VIRTUAL_MIRROR": 0, "DAMAGE_MULTIPLIER": 50,
        "FUEL_RATE": 150, "TYRE_WEAR_RATE": 200, "ALLOWED_TYRES_OUT": -1, "LEGAL_TYRES": "SV;S;M", "MAX_BALLAST_KG": 120,
        "START_RULE": 2, "RACE_GAS_PENALTY_DISABLED": 1, "MAX_CONTACTS_PER_KM": 3, "RACE_OVER_TIME": 240,
        "RESULT_SCREEN_TIME": 20, "QUALIFY_MAX_WAIT_PERC": 150, "RACE_PIT_WINDOW_START": 10, "RACE_PIT_WINDOW_END": 30,
        "KICK_QUORUM": 70, "VOTING_QUORUM": 60, "VOTE_DURATION": 30, "BLACKLIST_MODE": 2, "CLIENT_SEND_INTERVAL_HZ": 24,
    }
    assert {k: srv[k] for k in expected} == expected
    ini = api.get(f"{V}/servers/{sid}/server_cfg.ini").text
    assert "SUN_ANGLE=-32" in ini and "LEGAL_TYRES=SV;S;M" in ini and "BLACKLIST_MODE=2" in ini


def test_options_left_out_keep_what_the_server_has():
    sid = _setup()
    _apply(sid, abs_allowed=2, fuel_rate=150)
    again = _apply(sid, tc_allowed=1).json()["config"]["SERVER"]  # a later apply that doesn't mention abs / fuel
    assert again["ABS_ALLOWED"] == 2 and again["FUEL_RATE"] == 150 and again["TC_ALLOWED"] == 1


def test_weather_blocks_are_replaced_and_default_is_sane():
    sid = _setup()
    first = _apply(sid).json()["config"]
    assert first["WEATHER_0"]["BASE_TEMPERATURE_ROAD"] == 6  # relative to the ambient, not 42 °C asphalt
    two = [{"graphics": "3_clear", "ambient": 22, "road": 8, "wind_min": 5, "wind_max": 15, "wind_direction": 90},
           {"graphics": "7_heavy_clouds", "ambient": 15, "road": 2, "wind_min": 9, "wind_max": 3}]  # max below min
    cfg = _apply(sid, weather=two).json()["config"]
    assert cfg["WEATHER_0"]["BASE_TEMPERATURE_AMBIENT"] == 22 and cfg["WEATHER_0"]["WIND_BASE_DIRECTION"] == 90
    assert cfg["WEATHER_1"]["GRAPHICS"] == "7_heavy_clouds" and cfg["WEATHER_1"]["WIND_BASE_SPEED_MAX"] == 9  # raised to min
    one = _apply(sid, weather=two[:1]).json()["config"]
    assert "WEATHER_0" in one and "WEATHER_1" not in one  # no leftover block
    kept = _apply(sid, abs_allowed=1).json()["config"]  # weather not mentioned: untouched
    assert kept["WEATHER_0"]["BASE_TEMPERATURE_AMBIENT"] == 22


def test_dynamic_track_section():
    sid = _setup()
    cfg = _apply(sid, dynamic_track={"session_start": 80, "randomness": 4, "session_transfer": 70, "lap_gain": 60}).json()["config"]
    assert cfg["DYNAMIC_TRACK"] == {"SESSION_START": 80, "RANDOMNESS": 4, "SESSION_TRANSFER": 70, "LAP_GAIN": 60}
    assert "[DYNAMIC_TRACK]" in api.get(f"{V}/servers/{sid}/server_cfg.ini").text


def test_options_are_range_checked():
    sid = _setup()
    for bad in ({"abs_allowed": 3}, {"sun_angle": 81}, {"sun_angle": -81}, {"damage_multiplier": 1001},
                {"fuel_rate": 1001}, {"tyre_wear_rate": 1001}, {"allowed_tyres_out": 5},
                {"legal_tyres": "SV;../x"}, {"blacklist_mode": 3}, {"client_send_interval_hz": 5}, {"vote_duration": 0},
                {"weather": [{"graphics": "bad name!"}]}, {"weather": [{"ambient": 99}]}, {"weather": [{}] * 11},
                {"dynamic_track": {"session_start": 101}}):
        assert _apply(sid, **bad).status_code == 422, bad


def test_options_allow_high_multipliers_for_damage_and_wear():
    sid = _setup()
    r = _apply(sid, damage_multiplier=250, fuel_rate=700, tyre_wear_rate=800)
    assert r.status_code == 200
    srv = r.json()["config"]["SERVER"]
    assert srv["DAMAGE_MULTIPLIER"] == 250
    assert srv["FUEL_RATE"] == 700
    assert srv["TYRE_WEAR_RATE"] == 800
    ini = api.get(f"{V}/servers/{sid}/server_cfg.ini").text
    assert "DAMAGE_MULTIPLIER=250" in ini
    assert "FUEL_RATE=700" in ini
    assert "TYRE_WEAR_RATE=800" in ini


def test_saved_event_keeps_the_options():
    sid = _setup()
    body = {"title": "Lluvia", "session": {**BASE, "options": {"abs_allowed": 2, "weather": [{"graphics": "7_heavy_clouds"}]}}}
    eid = api.post(f"{V}/events", json=body).json()["id"]
    got = api.get(f"{V}/events/{eid}").json()["session"]["options"]
    assert got["abs_allowed"] == 2 and got["weather"][0]["graphics"] == "7_heavy_clouds" and got["fuel_rate"] is None
    r = api.post(f"{V}/events/{eid}/run", json={"server_id": sid, "restart": False})
    assert r.status_code == 200 and r.json()["config"]["WEATHER_0"]["GRAPHICS"] == "7_heavy_clouds"


def test_csp_extra_options_hide_in_the_welcome_message():
    from conftest import ADMIN
    from fastapi.testclient import TestClient
    from pathlib import Path
    from app import csp
    from app.config import settings
    from app.main import app
    api = TestClient(app, headers=ADMIN)
    ini = "[SCRIPT_1]\nSCRIPT = https://example.test/probe.lua\nREQUIRED = 0\n"
    assert csp.decode(csp.welcome_with_extra("Hola", ini)) == ini and csp.welcome_with_extra("Hola", "  ") == "Hola"
    msg = csp.welcome_with_extra("Hola", ini)
    assert msg.startswith("Hola" + "\t" * 32 + "$CSP0:") and "=" not in msg.split("$CSP0:")[1]   # padding trimmed, as CSP expects
    sid = api.post("/api/v1/servers", json={"name": "Csp"}).json()["id"]
    assert api.put(f"/api/v1/servers/{sid}/csp_extra", json={"text": ini}).json()["csp_extra"] == ini.strip()
    assert "WELCOME_MESSAGE=cfg/welcome.txt" in api.get(f"/api/v1/servers/{sid}/server_cfg.ini").text   # no plain welcome, but extra options need the file
    from app.db import engine
    from app.models import Server
    from app.servers import _write_instance
    from sqlmodel import Session
    with Session(engine) as s:
        d = _write_instance(s.get(Server, sid))
    assert csp.decode((d / "cfg" / "welcome.txt").read_text()) == ini.strip() + "\n"
    assert api.put(f"/api/v1/servers/{sid}/csp_extra", json={"text": ""}).json()["csp_extra"] == ""


def test_csp_scripts_are_on_by_default_and_switch_off_per_server():
    from conftest import ADMIN
    from fastapi.testclient import TestClient
    from app import csp
    from app.main import app
    from app.config import settings
    api = TestClient(app, headers=ADMIN)
    sid = api.post("/api/v1/servers", json={"name": "Scripts"}).json()["id"]
    assert api.get(f"/api/v1/servers/{sid}").json()["csp_scripts"] == {"hub": True, "trainer": True, "nascar": True}   # born with everything on
    settings.csp_hub = True   # (conftest switches the hub off for the older tests)
    try:
        both = csp.extra_for(sid, "[SCRIPT_100]\nSCRIPT = x\n")
        assert "opr_hub.lua" in both and "opr_trainer.lua" in both and "[SCRIPT_101]" in both and "[SCRIPT_102]" in both   # the admin's own script keeps 100
        r = api.put(f"/api/v1/servers/{sid}/csp_scripts", json={"hub": True, "trainer": False})
        assert r.status_code == 200 and r.json()["csp_scripts"] == {"hub": True, "trainer": False, "nascar": True}
        got = csp.extra_for(sid, "", "trainer")
        assert "opr_hub.lua" in got and "opr_trainer.lua" not in got
        assert "opr_hub.lua" not in csp.extra_for(sid, "", "hub") and csp.hub_enabled("hub") is False and csp.hub_enabled("trainer") is True
        assert csp.extra_for(sid, "", "hub,trainer") == ""
        # the NASCAR banners of the hub: only for a session that asks for NASCAR, and not when the admin switched them off
        nas = {"nascar": {"total": 70}}
        assert "NASCAR = 1" not in csp.extra_for(sid, "") and "NASCAR = 1" not in csp.extra_for(sid, "", "", {}) and "NASCAR = 1" not in csp.extra_for(sid, "", "", {"nascar": None})
        assert "NASCAR = 1" in csp.extra_for(sid, "", "", nas) and "NASCAR = 1" not in csp.extra_for(sid, "", "nascar", nas)
        r = api.put(f"/api/v1/servers/{sid}/csp_scripts", json={"hub": True, "trainer": True, "nascar": False})
        assert r.json()["csp_scripts"] == {"hub": True, "trainer": True, "nascar": False}
        r = api.put(f"/api/v1/servers/{sid}/csp_scripts", json={"hub": False, "trainer": True})   # an older panel does not send nascar: it stays off
        assert r.json()["csp_scripts"] == {"hub": False, "trainer": True, "nascar": False}
    finally:
        settings.csp_hub = False


def test_race_over_time_is_always_written_10_minutes_by_time_3_by_laps_and_a_choice_wins():
    sid = _setup()
    seen = lambda **kw: api.post(f"{V}/servers/{sid}/apply", json={**BASE, "restart": False, **kw}).json()["config"]["SERVER"]["RACE_OVER_TIME"]
    assert seen() == 180, "a race by laps: 3 minutes, not acServer's 30 s"
    assert seen(race_laps=None, race_min=20) == 600, "a race by time: the old 180 is raised to 10 minutes"
    assert seen(race_laps=None, race_min=20, options={"race_over_time": 240}) == 240, "the option wins"
    assert seen(race_laps=None, race_min=20) == 240, "and a choice stays on the next apply that does not mention it"


def test_a_session_can_be_unlimited_in_every_kind_and_nothing_goes_beyond():
    from app.schemas.servers import UNLIMITED_MIN
    sid = _setup()
    body = {**BASE, "restart": False, "practice_min": UNLIMITED_MIN, "qualify_min": UNLIMITED_MIN, "race_laps": None, "race_min": UNLIMITED_MIN}
    cfg = api.post(f"{V}/servers/{sid}/apply", json=body).json()["config"]
    assert (cfg["PRACTICE"]["TIME"], cfg["QUALIFY"]["TIME"], cfg["RACE"]["TIME"], cfg["RACE"]["LAPS"]) == (UNLIMITED_MIN,) * 3 + (0,)
    for field in ("practice_min", "qualify_min", "race_min"):
        assert api.post(f"{V}/servers/{sid}/apply", json={**body, field: UNLIMITED_MIN + 1}).status_code == 422, "more than the protocol carries is refused"


def test_unlimited_fits_acservers_32_bit_millisecond_clock():
    from app.schemas.servers import UNLIMITED_MIN
    assert UNLIMITED_MIN * 60 * 1000 < 2 ** 31, "65535 min measured on a real acServer: timeleft overflowed to a negative number and the session would end at once"


def test_a_qualifying_always_gets_its_overtime_unless_the_admin_says_otherwise():
    """acServer with QUALIFY_MAX_WAIT_PERC missing ends the qualifying the moment the time is up (measured); the manager writes Kunos' 120 and keeps what the admin sets."""
    sid = _setup()
    r = _apply(sid)
    assert r.status_code == 200 and r.json()["config"]["SERVER"]["QUALIFY_MAX_WAIT_PERC"] == 120, r.json()["config"]["SERVER"]
    assert _apply(sid, qualify_max_wait_perc=200).json()["config"]["SERVER"]["QUALIFY_MAX_WAIT_PERC"] == 200
    assert _apply(sid).json()["config"]["SERVER"]["QUALIFY_MAX_WAIT_PERC"] == 200, "applying again without saying keeps the admin's value"


def test_the_overtime_default_is_not_for_knockout_or_single_run_qualifyings_and_zero_turns_it_off():
    sid = _setup()
    assert _apply(sid, qualify_max_wait_perc=0).json()["config"]["SERVER"]["QUALIFY_MAX_WAIT_PERC"] == 0, "0 = the admin turns the overtime off"
    steps = [{"kind": "practice", "name": "P", "time_min": 5}, {"kind": "qualify", "name": "Q1", "time_min": 5, "stage": 1}, {"kind": "qualify", "name": "Q2", "time_min": 5, "stage": 2},
             {"kind": "qualify", "name": "Q3", "time_min": 5, "stage": 3}, {"kind": "practice", "name": "A", "time_min": 3}, {"kind": "race", "name": "R", "laps": 3}]
    r = api.post(f"{V}/servers/{sid}/apply", json={**BASE, "qualify_min": 5, "restart": False, "sequence": steps, "options": {}})
    assert r.status_code == 200, r.text
    assert "QUALIFY_MAX_WAIT_PERC" not in r.json()["config"]["SERVER"], "a knockout qualifying keeps its exact timing: no default overtime"
    sid2 = _setup()
    assert _apply(sid2).json()["config"]["SERVER"]["QUALIFY_MAX_WAIT_PERC"] == 120, "a plain qualifying gets it"


def test_block_votes_makes_every_vote_fail_and_closes_it_at_once():
    sid = _setup()
    srv = _apply(sid, block_votes=True).json()["config"]["SERVER"]
    assert (srv["KICK_QUORUM"], srv["VOTING_QUORUM"], srv["VOTE_DURATION"]) == (200, 200, 1)   # > 100 %: votes can never exceed the quorum
    ini = api.get(f"{V}/servers/{sid}/server_cfg.ini").text
    assert "KICK_QUORUM=200" in ini and "VOTING_QUORUM=200" in ini and "VOTE_DURATION=1" in ini and "BLOCK_VOTES" not in ini
    assert _apply(sid, abs_allowed=1).json()["config"]["SERVER"]["KICK_QUORUM"] == 200   # a later apply that does not mention it keeps the block
    assert _apply(sid, block_votes=True, kick_quorum=50).json()["config"]["SERVER"]["KICK_QUORUM"] == 200   # the block wins over a hand-set quorum


def test_lifting_the_block_restores_defaults_but_never_a_hand_set_quorum():
    sid = _setup()
    _apply(sid, block_votes=True)
    srv = _apply(sid, block_votes=False).json()["config"]["SERVER"]
    assert (srv["KICK_QUORUM"], srv["VOTING_QUORUM"], srv["VOTE_DURATION"]) == (85, 80, 20)
    _apply(sid, kick_quorum=70, voting_quorum=60, vote_duration=30)
    srv = _apply(sid, block_votes=False).json()["config"]["SERVER"]   # not blocked: nothing to lift
    assert (srv["KICK_QUORUM"], srv["VOTING_QUORUM"], srv["VOTE_DURATION"]) == (70, 60, 30)


def test_lifting_the_block_with_a_vote_field_in_the_same_request_and_after_a_raw_ini_upload():
    sid = _setup()
    _apply(sid, block_votes=True)
    srv = _apply(sid, block_votes=False, vote_duration=30).json()["config"]["SERVER"]   # the field sent with the lift must not hide the block
    assert (srv["KICK_QUORUM"], srv["VOTING_QUORUM"], srv["VOTE_DURATION"]) == (85, 80, 30)
    ini = api.get(f"{V}/servers/{sid}/server_cfg.ini").text.replace("KICK_QUORUM=85", "KICK_QUORUM=200").replace("VOTING_QUORUM=80", "VOTING_QUORUM=200").replace("VOTE_DURATION=30", "VOTE_DURATION=1")
    assert api.put(f"{V}/servers/{sid}/server_cfg.ini", content=ini).status_code == 200   # now every value is text, as after an import
    srv = _apply(sid, block_votes=False).json()["config"]["SERVER"]
    assert (srv["KICK_QUORUM"], srv["VOTING_QUORUM"], srv["VOTE_DURATION"]) == (85, 80, 20)


def test_the_start_is_locked_until_the_lights_unless_the_server_hands_it_to_the_games_rule():
    """With the hub the game's penalties are off, START_RULE included (locked until green). A server may hand the start back to the game: its own START_RULE (1 teleport, 2 drive-through) then applies."""
    from app.services import ini_generator as g
    ports = {"tcp": 1, "udp": 1, "http_internal": 2, "plugin": 3, "plugin_local": 4}
    cfg = lambda rule: {"SERVER": {"START_RULE": rule, "TRACK": "t"}}   # noqa: E731
    out = lambda lock, rule: g.server_cfg(cfg(rule), ports, False, True, 0, None, lock)   # noqa: E731
    assert "START_RULE=0" in out(True, 2)   # default: the manager's lock wins over the file
    assert "START_RULE=2" in out(False, 2) and "RACE_GAS_PENALTY_DISABLED=1" in out(False, 2)   # the rest of the game's penalties stay off
    assert "START_RULE=1" in out(False, 0)   # «the game decides» with a lock value in the file: the teleport, never the lock again


def test_the_start_rule_switch_is_per_server_and_keeps_the_other_switches():
    from conftest import ADMIN
    from fastapi.testclient import TestClient
    from app.main import app
    api = TestClient(app, headers=ADMIN)
    sid = api.post("/api/v1/servers", json={"name": "Start"}).json()["id"]
    assert api.get(f"/api/v1/servers/{sid}").json()["start_lock"] is True
    r = api.put(f"/api/v1/servers/{sid}/csp_scripts", json={"hub": True, "trainer": False, "startlock": False})
    assert r.json()["start_lock"] is False and r.json()["csp_scripts"]["trainer"] is False
    r = api.put(f"/api/v1/servers/{sid}/csp_scripts", json={"hub": True, "trainer": True})   # an older panel does not know the switch: it stays as it was
    assert r.json()["start_lock"] is False
    r = api.put(f"/api/v1/servers/{sid}/csp_scripts", json={"hub": True, "trainer": True, "startlock": True})
    assert r.json()["start_lock"] is True
