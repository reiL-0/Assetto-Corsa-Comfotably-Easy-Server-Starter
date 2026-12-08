"""Explicit league rulebook overrides (`Rulebook.overrides`):
- None (legacy / every saved rulebook): omitted from dumps and identical behavior to before.
- A list: ONLY listed sections override the server (even at their default, or None to switch cuts/drs off);
  unlisted sections reset to defaults on the model and fall back to the server's own rules (including neutralization, flags and give_back).
"""

import hashlib
import time

import pytest
from conftest import ADMIN
from fastapi.testclient import TestClient
from sqlmodel import Session

from app import league
from app.config import settings
from app.db import engine
from app.main import app
from app.models import Championship, Event, LeagueMember, Schedule, Server
from app.rulebook import (
    OVERRIDE_SECTIONS,
    PRESETS,
    BlueRule,
    CatalogueItem,
    CutRule,
    Detectors,
    DrsRule,
    FlagsRule,
    GiveBackRule,
    MandatoryPitRule,
    Neutralization,
    PitCfg,
    RequiredApps,
    Rulebook,
    Scoring,
    VscCfg,
)

V = "/api/v1"
api = TestClient(app, headers=ADMIN)
DRIVER_A = "76561190000000091"


def _make_server(name: str, rules: dict | None = None) -> int:
    sid = api.post(f"{V}/servers", json={"name": name}).json()["id"]
    if rules is not None:
        with Session(engine) as s:
            srv = s.get(Server, sid)
            srv.rules = rules
            s.add(srv)
            s.commit()
    return sid


def _attach_running_league(sid: int, name: str, rulebook: dict) -> int:
    with Session(engine) as s:
        c = Championship(name=name, rulebook=rulebook)
        s.add(c)
        s.commit()
        ev = Event(title=f"ev-{name}", league_id=c.id, data={})
        s.add(ev)
        s.commit()
        s.add(Schedule(server_id=sid, event_id=ev.id, start_at=time.time(), state="running"))
        s.commit()
        cid = c.id
    league.invalidate_rule_cache(sid)
    return cid


def test_overrides_validation_and_reset_of_unlisted_sections():
    # Every Detector field except required_apps, plus neutralization, is allowed.
    expected = (frozenset(Detectors.model_fields) - {"required_apps"}) | {"neutralization"}
    assert OVERRIDE_SECTIONS == expected
    rb_all = Rulebook(overrides=sorted(expected))
    assert rb_all.overrides == sorted(expected)
    assert Rulebook(overrides=[]).overrides == []
    assert Rulebook(overrides=None).overrides is None

    for bad in (
        {"overrides": ["required_apps"]},
        {"overrides": ["scoring"]},
        {"overrides": ["catalogue"]},
        {"overrides": ["unknown"]},
        {"overrides": ["cuts", "cuts"]},
        {"overrides": "cuts"},
        {"overrides": [123]},
    ):
        with pytest.raises(ValueError):
            Rulebook.model_validate(bad)

    # Unlisted sections are reset to defaults so scoring/counting code never reads stale values,
    # while listed sections and league-only sections (scoring, catalogue) stay untouched.
    rb = Rulebook(
        overrides=["blue"],
        scoring=Scoring(table=[10, 5, 1]),
        catalogue=[CatalogueItem(key="p5", name="5s", kind="time", value=5)],
        neutralization=Neutralization(mode="off", default_mode="FCY", max_auto_time_penalty_s=25),
        detectors=Detectors(
            cuts=CutRule(cuts_per_step=1, step_seconds=5, max_seconds=30, tolerance=1),
            drs=DrsRule(start_laps_off=5),
            blue=BlueRule(yield_s=25),
            flags=FlagsRule(yellow="off"),
            give_back=GiveBackRule(enabled=False, seconds=12, window_s=45),
            vsc=VscCfg(vsc_kmh=90),
            pit=PitCfg(limit_kmh=80),
            mandatory_pit=MandatoryPitRule(from_lap=3),
            required_apps=RequiredApps(apps=["lua/test_app"], mode="kick"),
        ),
    )
    plain = Detectors()
    assert rb.detectors.blue.yield_s == 25
    assert rb.detectors.cuts is None
    assert rb.detectors.drs is None
    assert rb.detectors.flags == plain.flags
    assert rb.detectors.give_back == plain.give_back
    assert rb.detectors.vsc == plain.vsc
    assert rb.detectors.pit == plain.pit
    assert rb.detectors.mandatory_pit is None
    assert rb.detectors.required_apps is None
    assert rb.neutralization == Neutralization()
    assert rb.scoring.table == [10, 5, 1]
    assert [i.key for i in rb.catalogue] == ["p5"]


def test_none_overrides_is_omitted_from_dump_and_keeps_legacy_behavior():
    league._EFFECTIVE.clear()
    rb = Rulebook(detectors=Detectors(cuts=CutRule(cuts_per_step=1, step_seconds=5, max_seconds=30, tolerance=2)))
    assert rb.overrides is None
    dumped = rb.model_dump()
    assert "overrides" not in dumped
    assert "overrides" not in rb.model_dump(mode="json")
    assert '"overrides"' not in rb.model_dump_json()
    assert "overrides" not in PRESETS["vrl-base"].model_dump()
    # Explicit overrides=None produces the exact same JSON and revision hash.
    rb_explicit_none = Rulebook.model_validate({**dumped, "overrides": None})
    assert rb_explicit_none.model_dump() == dumped
    assert hashlib.sha256(rb_explicit_none.model_dump_json().encode()).hexdigest() == hashlib.sha256(rb.model_dump_json().encode()).hexdigest()

    # Empty list is preserved in dumps and survives round-trip validation.
    rb_empty = Rulebook(overrides=[])
    assert rb_empty.model_dump()["overrides"] == []
    assert Rulebook.model_validate(rb_empty.model_dump()).overrides == []

    # Legacy merge behavior with overrides=None is unchanged.
    sid = _make_server(
        "ov-legacy",
        rules={
            "detectors": {
                "drs": DrsRule(start_laps_off=5).model_dump(),
                "flags": {"yellow": "off"},
            },
            "neutralization": {"mode": "shadow", "default_mode": "FCY"},
        },
    )
    _attach_running_league(sid, "Legacy", rb.model_dump())
    assert league.rulebook_overrides(rb) == ["cuts", "neutralization"]
    r = league.effective_rules(sid)
    assert r["drs"]["start_laps_off"] == 5 and getattr(r["drs"], "live_only", False)
    assert r["flag_modes"]["yellow"] == "off"
    assert r["give_back"] == {"seconds": 5, "window_s": 30}
    assert r["neutralization"]["mode"] == "live" and r["neutralization"]["default_mode"] == "VSC"
    assert r["cut"]["max"] == 2 and not getattr(r["cut"], "live_only", False)


def test_pinned_default_wins_over_server_setting():
    league._EFFECTIVE.clear()
    sid = _make_server(
        "ov-pinned",
        rules={
            "detectors": {
                "cuts": CutRule(tolerance=4, cuts_per_step=1, step_seconds=5, max_seconds=60, ladder=[0, 10]).model_dump(),
                "drs": DrsRule(start_laps_off=5).model_dump(),
                "flags": {"yellow": "off", "blue": "off"},
                "blue": {"yield_s": 30},
                "give_back": {"enabled": False, "seconds": 12, "window_s": 45},
                "vsc": {"vsc_kmh": 100},
                "pit": {"limit_kmh": 80, "tolerance_kmh": 5, "penalty_s": 10},
                "mandatory_pit": MandatoryPitRule(from_lap=3).model_dump(),
                "required_apps": {"apps": ["lua/required_one"], "mode": "kick"},
            },
            "neutralization": {"mode": "off", "default_mode": "FCY"},
        },
    )
    pinned = ["cuts", "drs", "flags", "blue", "give_back", "vsc", "pit", "mandatory_pit", "neutralization"]
    rb = Rulebook(overrides=pinned)   # every listed section sits at its default (cuts/drs/mandatory_pit = None)
    _attach_running_league(sid, "Pinned", rb.model_dump())

    assert league.rulebook_overrides(rb) == pinned
    r = league.effective_rules(sid)
    assert r["cut"] is None, "listing cuts as None switches cuts off over the server"
    assert league.cut_rule_cached(sid) is None, "cached cut_rule keeps explicit None instead of falling back to DEFAULT_CUT_RULE"
    assert r["drs"] is None, "listing drs as None switches DRS off over the server"
    assert set(r["flag_modes"].values()) == {"live"}, "pinned default flags win over server's off"
    assert r["flag_rules"]["blue"]["yield_s"] == 15, "pinned default blue wins over server's 30 s"
    assert r["give_back"] == {"seconds": 5, "window_s": 30}, "pinned default give_back wins over server's disabled"
    assert r["vsc"]["vsc_kmh"] == 60 and r["neutralization"]["vsc"]["vsc_kmh"] == 60
    assert r["pit"] is None, "pinned default pit (limit_kmh=0) switches pit limit off over server's 80"
    assert r["flag_rules"]["mandatory_pit"] is None, "pinned default mandatory_pit=None switches it off over server's"
    assert r["neutralization"]["mode"] == "live" and r["neutralization"]["default_mode"] == "VSC"
    with Session(engine) as s:
        assert league.server_detectors(s.get(Server, sid))[0].required_apps.apps == ["lua/required_one"]


def test_unlisted_sections_including_neutralization_flags_and_give_back_use_server_logic(monkeypatch):
    league._EFFECTIVE.clear()
    monkeypatch.setattr(settings, "flag_modes_default", "off")
    sid = _make_server(
        "ov-server",
        rules={
            "detectors": {
                "cuts": CutRule(tolerance=3, cuts_per_step=1, step_seconds=5, max_seconds=60, ladder=[0, 5]).model_dump(),
                "drs": DrsRule(start_laps_off=4).model_dump(),
                "blue": {"yield_s": 25},
                "pit": {"limit_kmh": 70, "tolerance_kmh": 5, "penalty_s": 0},
            },
            "neutralization": {"mode": "shadow", "default_mode": "FCY", "slow_car": {"pace_ratio": 0.5, "sustained_s": 12}},
        },
    )
    cid = _attach_running_league(sid, "EmptyOverrides", Rulebook(overrides=[]).model_dump())
    try:
        r = league.effective_rules(sid)
        assert r["neutralization"]["mode"] == "shadow"
        assert r["neutralization"]["default_mode"] == "FCY"
        assert r["neutralization"]["slow_car"]["pace_ratio"] == 0.5
        assert r["neutralization"]["rulebook_revision"] is None
        assert set(r["flag_modes"].values()) == {"off"}, "flags not listed -> server logic (flag_modes_default)"
        assert r["give_back"] is None, "give_back not listed and not set on server -> None, as with no league"
        assert r["drs"]["start_laps_off"] == 4 and getattr(r["drs"], "live_only", False)
        assert r["cut"]["max"] == 3 and r["cut"]["ladder"] == [0, 5] and getattr(r["cut"], "live_only", False)
        assert r["flag_rules"]["blue"]["yield_s"] == 25
        assert r["pit"]["limit_kmh"] == 70

        # Server screen and league rulebook endpoints report empty overrides and server neutralization.
        srv_rules = api.get(f"{V}/servers/{sid}/rules").json()
        assert srv_rules["league_overrides"]["sections"] == []
        assert srv_rules["effective_neutralization"]["default_mode"] == "FCY"
        lg_rb = api.get(f"{V}/championships/{cid}/rulebook").json()
        assert lg_rb["overrides_server"] == [] and lg_rb["rulebook"]["overrides"] == []

        # Server without cuts -> falls back to DEFAULT_CUT_RULE (live-only), and server give_back/flags apply when set.
        sid2 = _make_server(
            "ov-server-2",
            rules={
                "detectors": {
                    "give_back": {"enabled": True, "seconds": 9, "window_s": 20},
                    "flags": {"yellow": "live", "blue": "off"},
                }
            },
        )
        _attach_running_league(sid2, "EmptyOverrides2", Rulebook(overrides=[]).model_dump())
        r2 = league.effective_rules(sid2)
        assert r2["cut"] == league.DEFAULT_CUT_RULE and getattr(r2["cut"], "live_only", False)
        assert r2["give_back"] == {"seconds": 9, "window_s": 20}
        assert r2["flag_modes"]["yellow"] == "live" and r2["flag_modes"]["blue"] == "off"
    finally:
        league._EFFECTIVE.clear()


def test_partial_overrides_api_and_event_rule_snapshots():
    league._EFFECTIVE.clear()
    cid = api.post(f"{V}/championships", json={"name": "Partial"}).json()["id"]
    assert api.put(f"{V}/championships/{cid}/rulebook", json={"overrides": ["required_apps"]}).status_code == 422
    assert api.put(f"{V}/championships/{cid}/rulebook", json={"overrides": ["cuts", "cuts"]}).status_code == 422

    payload = {
        "overrides": ["cuts"],
        "detectors": {
            "cuts": {"tolerance": 1, "cuts_per_step": 1, "step_seconds": 5, "max_seconds": 30},
            "blue": {"yield_s": 40},   # not in overrides -> must be reset to default
        },
        "neutralization": {"mode": "off", "default_mode": "FCY"},   # not in overrides -> must be reset
    }
    put = api.put(f"{V}/championships/{cid}/rulebook", json=payload)
    assert put.status_code == 200
    saved = put.json()
    assert saved["overrides"] == ["cuts"]
    assert saved["detectors"]["cuts"]["tolerance"] == 1
    assert saved["detectors"]["blue"]["yield_s"] == 15
    assert saved["neutralization"]["mode"] == "live" and saved["neutralization"]["default_mode"] == "VSC"

    got = api.get(f"{V}/championships/{cid}/rulebook").json()
    assert got["overrides_server"] == ["cuts"]

    # Running on a server with custom neutralization: server neutralization wins, league cuts win.
    sid = _make_server("ov-partial", rules={"neutralization": {"default_mode": "FCY", "max_auto_time_penalty_s": 20}})
    with Session(engine) as s:
        ev = Event(title="partial-ev", league_id=cid, data={})
        s.add(ev)
        s.commit()
        s.add(Schedule(server_id=sid, event_id=ev.id, start_at=time.time(), state="running"))
        s.commit()
    league.invalidate_rule_cache(sid)
    r = league.effective_rules(sid)
    assert r["cut"]["max"] == 1 and r["cut"]["cap"] == 20 and not getattr(r["cut"], "live_only", False)
    assert r["neutralization"]["default_mode"] == "FCY"
    assert api.get(f"{V}/servers/{sid}/rules").json()["league_overrides"]["sections"] == ["cuts"]

    # Event-level cuts_rule / drs_rule survive snapshot serialization even when the league has overrides=[].
    cid_empty = api.post(f"{V}/championships", json={"name": "EmptySnap"}).json()["id"]
    assert api.put(f"{V}/championships/{cid_empty}/rulebook", json={"overrides": []}).status_code == 200
    with Session(engine) as s:
        s.add(LeagueMember(championship_id=cid_empty, guid=DRIVER_A, name="Driver A"))
        ev_custom = Event(
            title="ev-custom",
            league_id=cid_empty,
            data={
                "name": "Custom",
                "track": "spa",
                "cars": ["bmw"],
                "cuts_rule": {"tolerance": 2, "cuts_per_step": 1, "step_seconds": 5, "max_seconds": 20},
                "drs_rule": {"start_laps_off": 3},
            },
        )
        s.add(ev_custom)
        s.commit()
        applied = league.session_for(s, ev_custom, 0, notify=False)
        reloaded = Rulebook.model_validate(applied.rulebook_snapshot.model_dump())
        assert reloaded.detectors.cuts is not None and reloaded.detectors.cuts.tolerance == 2
        assert reloaded.detectors.drs is not None and reloaded.detectors.drs.start_laps_off == 3
        assert set(reloaded.overrides) == {"cuts", "drs"}
