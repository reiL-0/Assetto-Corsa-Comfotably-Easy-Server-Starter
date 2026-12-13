"""Every option the admin can put in the server rules or in «new session» is written by the MANAGER (the real /apply endpoint), and the REAL acServer of the local simulator starts with
exactly that cfg + entry list, takes fake drivers (ops/fake_client.py), runs and stays alive: no refusal to start, no crash, no error line in its log.

One variant = one server start (~6 s). Run it alone, or in parallel with `-n 3` (each worker has ports of its own):
    pytest tests/test_option_matrix.py -n 3
It does NOT cover the CSP hub (Lua, needs the game) nor what the live rules do with the packets (the other tests do)."""
import os
import re
import shutil
import time
from pathlib import Path

import pytest
from conftest import ADMIN
from fastapi.testclient import TestClient

import test_fake_client as tf
from app import content
from app.main import app

V = "/api/v1"
api = TestClient(app, headers=ADMIN)
G = tf.GUIDS
BASE = {"name": "Matrix", "track": "magione", "cars": ["bmw_m3_e30"], "max_clients": 3, "practice_min": 5, "qualify_min": 3, "race_laps": 3}
BAD_LOG = re.compile(r"(?i)segmentation|terminate called|exception|abort|core dumped|^ERROR[: ]|cannot (?:open|load|find)|can't open|failed to (?:open|load|parse|bind|start)|unknown (?:car|track)|address already in use|panic")   # (acServer's «WARNING: X was ..., setting to default» and the lobby's DNS lookup are not failures)


def entries(*, spectator=False, ballast=0, restrictor=0, team=""):
    return [{"model": "bmw_m3_e30", "guid": str(G[i]), "driver_name": tf.NAMES[i], "team": team, "ballast": ballast, "restrictor": restrictor, "spectator": spectator and i == 2} for i in range(3)]


W = {"graphics": "3_clear", "ambient": 22, "road": 8, "wind_min": 5, "wind_max": 15, "wind_direction": 90}
OPTIONS = {   # one option at a time at the edges of what the form accepts, and a typical value
    "sun_angle_min": {"sun_angle": -80}, "sun_angle_max": {"sun_angle": 80}, "time_mult_0": {"time_of_day_mult": 0}, "time_mult_100": {"time_of_day_mult": 100},
    "abs_0": {"abs_allowed": 0}, "abs_2": {"abs_allowed": 2}, "tc_0": {"tc_allowed": 0}, "tc_2": {"tc_allowed": 2}, "stability_on": {"stability_allowed": True},
    "autoclutch_off": {"autoclutch_allowed": False}, "blankets_off": {"tyre_blankets_allowed": False}, "mirror_on": {"force_virtual_mirror": True},
    "damage_0": {"damage_multiplier": 0}, "damage_1000": {"damage_multiplier": 1000}, "fuel_0": {"fuel_rate": 0}, "fuel_1000": {"fuel_rate": 1000},
    "wear_0": {"tyre_wear_rate": 0}, "wear_1000": {"tyre_wear_rate": 1000}, "tyres_out_never": {"allowed_tyres_out": -1}, "tyres_out_4": {"allowed_tyres_out": 4},
    "tyres_legal_list": {"legal_tyres": "SV;S;M;H"}, "ballast_max": {"max_ballast_kg": 10000}, "start_rule_1": {"start_rule": 1}, "start_rule_2": {"start_rule": 2},
    "gas_pen_off": {"race_gas_penalty_disabled": True}, "contacts_km_off": {"max_contacts_per_km": -1}, "contacts_km_50": {"max_contacts_per_km": 50},
    "race_over_0": {"race_over_time": 0}, "race_over_3600": {"race_over_time": 3600}, "screen_0": {"result_screen_time": 0}, "screen_600": {"result_screen_time": 600},
    "q_wait_0": {"qualify_max_wait_perc": 0}, "q_wait_1000": {"qualify_max_wait_perc": 1000}, "pit_window": {"race_pit_window_start": 1, "race_pit_window_end": 2},
    "quorum_0": {"kick_quorum": 0, "voting_quorum": 0, "vote_duration": 1}, "quorum_100": {"kick_quorum": 100, "voting_quorum": 100, "vote_duration": 300},
    "block_votes": {"block_votes": True}, "blacklist_2": {"blacklist_mode": 2}, "send_hz_10": {"client_send_interval_hz": 10}, "send_hz_60": {"client_send_interval_hz": 60},
    "weather_one": {"weather": [W]}, "weather_two": {"weather": [W, {**W, "graphics": "7_heavy_clouds", "ambient": 5, "road": 0, "wind_min": 40, "wind_max": 40}]},
    "w_ambient_min": {"weather": [{**W, "ambient": -10}]}, "w_ambient_max": {"weather": [{**W, "ambient": 44}]}, "w_road_min": {"weather": [{**W, "road": -20}]}, "w_road_max": {"weather": [{**W, "ambient": 20, "road": 50, "road_var": 0}]},
    "w_ambient_var_max": {"weather": [{**W, "ambient": 25, "ambient_var": 20}]}, "w_road_var_max": {"weather": [{**W, "road_var": 20}]}, "w_wind_min_max": {"weather": [{**W, "wind_min": 40, "wind_max": 40}]},
    "w_wind_40": {"weather": [{**W, "wind_min": 40, "wind_max": 40}]}, "w_wind_dir_359": {"weather": [{**W, "wind_direction": 359}]},
    "weather_ten": {"weather": [W] * 10}, "wind_dir_var": {"weather": [{**W, "wind_direction_var": 359, "ambient_var": 20, "road_var": 20, "ambient": 5, "road": 5}]},
    "dyn_track_0": {"dynamic_track": {"session_start": 0, "randomness": 0, "session_transfer": 0, "lap_gain": 0}},
    "dyn_track_100": {"dynamic_track": {"session_start": 100, "randomness": 100, "session_transfer": 100, "lap_gain": 1000}},
}
SESSIONS = {
    "practice_only": {"qualify_min": None, "race_laps": None}, "qualify_only": {"practice_min": None, "race_laps": None}, "race_only": {"practice_min": None, "qualify_min": None},
    "race_timed": {"race_laps": None, "race_min": 4}, "race_999_laps": {"race_laps": 999}, "race_wait_0": {"race_wait_s": 0}, "race_wait_600": {"race_wait_s": 600},
    "no_loop": {"loop": False}, "reversed_1": {"reversed_grid": 1}, "reversed_all": {"reversed_grid": -1}, "reversed_50": {"reversed_grid": 50},
    "password": {"password": "abc123"}, "admin_password": {"admin_password": "adm1n"}, "no_pickup": {"pickup": False, "entries": entries()}, "max_clients_1": {"max_clients": 1},
    "max_clients_50": {"max_clients": 50}, "locked_entries": {"entries": entries(), "locked": True}, "entries_open": {"entries": entries()},
    "entries_team": {"entries": entries(team="Team A")}, "entries_ballast": {"entries": entries(ballast=150)}, "entries_restrictor": {"entries": entries(restrictor=100)},
    "entries_spectator": {"entries": entries(spectator=True)}, "ballast_all": {"ballast": 80}, "restrictor_all": {"restrictor": 50},
    "welcome": {"welcome": "Reglas: respeta los límites. Rules: respect the limits."}, "random_skins": {"random_skins": True},
    "unlimited_practice": {"practice_min": 30000, "qualify_min": None, "race_laps": None}, "unlimited_race": {"practice_min": None, "qualify_min": None, "race_laps": None, "race_min": 30000},
    "rolling_f1": {"rolling": "f1"}, "rolling_nascar": {"rolling": "nascar"}, "rolling_off": {"rolling": "off"}, "nascar_stages": {"nascar": {"total": 10}},
    "cuts_off_all": {"cuts_off": ["practice", "qualify", "race"]}, "drs_off": {"drs_off": True}, "pace_bot_off": {"pace_source": "off"}, "pace_kmh": {"pace_kmh": 30},
    "pace_kmh_250": {"pace_kmh": 250}, "grid_from_qualify": {"grid_from_qualify": True},
}
VARIANTS = {**{f"opt_{k}": {"options": v} for k, v in OPTIONS.items()}, **{f"ses_{k}": {"session": v} for k, v in SESSIONS.items()}}


def _manager_files(session: dict, options: dict) -> tuple[str, str]:
    """What the manager itself writes for this form: the real /apply, then the two files of the instance."""
    t, c = content._tracks_dir(), content._cars_dir()
    (t / "magione" / "data").mkdir(parents=True, exist_ok=True)
    (t / "magione" / "data" / "surfaces.ini").write_text("x")
    (c / "bmw_m3_e30").mkdir(exist_ok=True)
    (c / "bmw_m3_e30" / "data.acd").write_text("x")
    sid = api.post(f"{V}/servers", json={"name": "matrix"}).json()["id"]
    body = {**BASE, **{k: v for k, v in session.items()}, "options": options, "restart": False}
    body = {k: v for k, v in body.items() if v is not None}
    r = api.post(f"{V}/servers/{sid}/apply", json=body)
    assert r.status_code == 200, f"the manager refused its own options: {r.status_code} {r.text[:300]}"
    return api.get(f"{V}/servers/{sid}/server_cfg.ini").text, api.get(f"{V}/servers/{sid}/entry_list.ini").text


def _put(cfg_text: str, entry_text: str, rig):
    """The manager's files in the simulator's copy, with the simulator's ports; nothing else is touched (sessions keep their own times)."""
    rig.srv.terminate()
    rig.srv.wait(5)
    time.sleep(0.5)
    cfg = cfg_text
    for key, val in (("UDP_PORT", tf.GAME), ("TCP_PORT", tf.GAME), ("HTTP_PORT", tf.HTTP), ("UDP_PLUGIN_LOCAL_PORT", tf.PLUGIN_SRV), ("UDP_PLUGIN_ADDRESS", f"127.0.0.1:{tf.PLUGIN_ME}")):
        cfg = re.sub(rf"(?m)^{key}=.*$", f"{key}={val}", cfg) if re.search(rf"(?m)^{key}=", cfg) else cfg.replace("[SERVER]\n", f"[SERVER]\n{key}={val}\n", 1)
    cfg = re.sub(r"(?m)^WELCOME_MESSAGE=.*\n", "", cfg)   # (the welcome file lives in the manager's instance folder, not in the simulator's copy)
    cfg = re.sub(r"(?m)^REGISTER_TO_LOBBY=.*$", "REGISTER_TO_LOBBY=0", cfg)
    (rig.dir / "cfg" / "server_cfg.ini").write_text(cfg)
    (rig.dir / "cfg" / "entry_list.ini").write_text(re.sub(r"(?m)^SKIN=.*$", "SKIN=", entry_text))
    rig.log.write("\n=== manager cfg ===\n" + cfg + "\n=== run ===\n")
    rig.log.flush()
    rig.restart()


@pytest.mark.parametrize("name", sorted(VARIANTS))
def test_the_real_acserver_starts_with_what_the_manager_writes(name, tmp_path):
    spec = VARIANTS[name]
    cfg, entry = _manager_files(spec.get("session", {}), spec.get("options", {}))
    rig = tf.Rig(tmp_path)
    try:
        _put(cfg, entry, rig)
        n = min(3, int(re.search(r"(?m)^MAX_CLIENTS=(\d+)", cfg).group(1)))
        ds = rig.join(n)
        time.sleep(2.5)
        assert rig.srv.poll() is None, f"acServer died with {name}"
        assert all(d.session_id >= 0 and not getattr(d, "refused", None) for d in ds), f"a driver was refused with {name}: {[getattr(d, 'refused', None) for d in ds]}"
        for i, d in enumerate(ds):
            d.lap(90000 + 1000 * i)
        time.sleep(1.0)
        assert rig.srv.poll() is None, f"acServer died after a lap with {name}"
        log = (tmp_path / "srv.log").read_text(errors="replace")
        after = log.split("=== run ===", 1)[1]
        bad = [ln for ln in after.splitlines() if BAD_LOG.search(ln) and not ln.startswith('WARNING') and 'lookup' not in ln]
        assert not bad, f"{name}: the server log has error lines: {bad[:4]}"
    finally:
        rig.close()


@pytest.mark.parametrize("weather", [
    {"ambient": 50}, {"ambient": 30, "ambient_var": 20}, {"wind_max": 41}, {"wind_min": 60}, {"ambient": 30, "road": 44}, {"ambient": 20, "road": 31, "ambient_var": 10, "road_var": 15},
])
def test_a_weather_acserver_would_refuse_never_gets_to_the_server(weather):
    """Measured on the real acServer: it refuses to START (the whole server stays down) with a base wind above 40, an ambient + its variation above 45 or a road temperature above 75."""
    from pydantic import ValidationError

    from app.schemas.servers import WeatherIn
    with pytest.raises(ValidationError):
        WeatherIn(**weather)
    WeatherIn(ambient=44, road=29, ambient_var=1, road_var=1, wind_min=40, wind_max=40)   # the edge itself is fine


def test_a_server_nobody_could_join_is_refused_when_it_is_applied():
    """pickup off + no Steam ID in the entry list: the real acServer closes every connection (found by the matrix on 2026-12-13): the manager says so before it starts."""
    t, c = content._tracks_dir(), content._cars_dir()
    (t / "magione" / "data").mkdir(parents=True, exist_ok=True)
    (t / "magione" / "data" / "surfaces.ini").write_text("x")
    (c / "bmw_m3_e30").mkdir(exist_ok=True)
    (c / "bmw_m3_e30" / "data.acd").write_text("x")
    sid = api.post(f"{V}/servers", json={"name": "np"}).json()["id"]
    r = api.post(f"{V}/servers/{sid}/apply", json={**BASE, "pickup": False, "restart": False})
    assert r.status_code == 400 and "pickup" in r.text
    ok = api.post(f"{V}/servers/{sid}/apply", json={**BASE, "pickup": False, "entries": entries(), "restart": False})
    assert ok.status_code == 200


def test_the_raw_config_of_a_server_gets_the_same_weather_limits():
    """The advanced editor writes [WEATHER_n] straight into the config: a wind of 60 there also stopped the real acServer from starting."""
    bad = {"WEATHER_0": {"GRAPHICS": "3_clear", "BASE_TEMPERATURE_AMBIENT": 20, "BASE_TEMPERATURE_ROAD": 6, "VARIATION_AMBIENT": 1, "VARIATION_ROAD": 1, "WIND_BASE_SPEED_MIN": 0, "WIND_BASE_SPEED_MAX": 60}}
    assert api.post(f"{V}/servers", json={"name": "rawbad", "config": bad}).status_code == 422
    ok = {"WEATHER_0": {**bad["WEATHER_0"], "WIND_BASE_SPEED_MAX": 40}}
    assert api.post(f"{V}/servers", json={"name": "rawok", "config": ok}).status_code in (200, 201)


@pytest.mark.parametrize("wx", [{"WIND_BASE_SPEED_MAX": 60}, {"wind_base_speed_max": "60"}, {"BASE_TEMPERATURE_AMBIENT": "44", "VARIATION_AMBIENT": "5"}])
def test_the_raw_weather_check_does_not_depend_on_one_key_its_case_or_a_number_written_as_text(wx):
    assert api.post(f"{V}/servers", json={"name": "rawx", "config": {"WEATHER_0": {"GRAPHICS": "3_clear", **wx}}}).status_code == 422


@pytest.mark.parametrize("wx", [{"VARIATION_AMBIENT": "nan"}, {"VARIATION_AMBIENT": "-inf", "BASE_TEMPERATURE_AMBIENT": 100}, {"WIND_BASE_SPEED_MAX": 10 ** 400}, {"WIND_BASE_SPEED_MAX": "60;x"},
                                {"WIND_BASE_SPEED_MAX": True}, {"WIND_BASE_SPEED_MAX": 99, "wind_base_speed_max": 0}, {"BASE_TEMPERATURE_AMBIENT": 60, "VARIATION_AMBIENT": -20}])
def test_the_raw_weather_check_refuses_what_a_float_would_wave_through(wx):
    r = api.post(f"{V}/servers", json={"name": "rawy", "config": {"WEATHER_0": {"GRAPHICS": "3_clear", **wx}}})
    assert r.status_code == 422, (wx, r.status_code, r.text[:150])


def test_a_car_section_in_the_config_is_checked_even_with_an_entry_list():
    r = api.post(f"{V}/servers", json={"name": "rawz", "entry_list": [{"MODEL": "bmw_m3_e30"}], "config": {"CAR_0": {"X": "1\n[WEATHER_0]\nWIND_BASE_SPEED_MAX=99"}}})
    assert r.status_code == 422, r.text[:150]
