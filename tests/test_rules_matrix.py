"""Every rule the admin can choose in a server's rules (flags, DRS, track limits, give-back, VSC/FCY, mandatory pit, caution, neutralization...) at the edges of what the form accepts and with each
choice of every list/switch: the real PATCH /rules either saves it (200) or says why not (422) - never a 500 -, what the live race control reads from it (`league.effective_rules`) builds, and a
RaceControl that is handed those rules lives through a few hundred random events (flags, pit stops, laps, cuts, contacts, penalties) without an exception. Fields are read from the pydantic models, so a
rule added tomorrow is swept too."""
import random
import types
import typing

import pytest
from conftest import ADMIN
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app import league
from app.live import racecontrol as m
from app.main import app
from app.rulebook import Detectors, Neutralization

V = "/api/v1"
api = TestClient(app, headers=ADMIN)


def _inner(ann):
    """(the type without Optional, whether None is allowed)"""
    if typing.get_origin(ann) in (typing.Union, types.UnionType):
        args = [a for a in typing.get_args(ann) if a is not type(None)]
        return (args[0] if len(args) == 1 else ann), len(args) != len(typing.get_args(ann))
    return ann, False


def _bounds(info):
    lo = hi = None
    for md in info.metadata:
        lo = getattr(md, "ge", getattr(md, "gt", lo)) if hasattr(md, "ge") or hasattr(md, "gt") else lo
        hi = getattr(md, "le", getattr(md, "lt", hi)) if hasattr(md, "le") or hasattr(md, "lt") else hi
    return lo, hi


def values_of(name, info):
    """The values worth trying for one field: both ends of a number, each choice of a Literal, both of a bool."""
    ann, _ = _inner(info.annotation)
    out = []
    if ann is bool:
        out = [True, False]
    elif typing.get_origin(ann) is typing.Literal:
        out = list(typing.get_args(ann))
    elif ann in (int, float):
        lo, hi = _bounds(info)
        for v in (lo, hi):
            if v is not None:
                out.append(ann(v) if ann is int else float(v))
        if lo is not None and ann is float and info.metadata and any(hasattr(md, "gt") for md in info.metadata):
            out[0] = float(lo) + 0.01   # (a strict lower bound)
    return out


def variants_of(model: type[BaseModel], prefix=()):
    """[(path, value)]: one field of the model (or of a model nested in it) at a time."""
    for name, info in model.model_fields.items():
        ann, optional = _inner(info.annotation)
        if isinstance(ann, type) and issubclass(ann, BaseModel):
            if optional:
                yield (*prefix, name), None
            yield (*prefix, name), ann().model_dump() if not optional else ann.model_validate({}).model_dump() if _can_default(ann) else {}
            yield from variants_of(ann, (*prefix, name))
        else:
            for v in values_of(name, info):
                yield (*prefix, name), v


def _can_default(model):
    try:
        model.model_validate({})
        return True
    except Exception:
        return False


BASES = {   # sections with REQUIRED fields: one field at a time over a valid whole
    ("detectors", "cuts"): {"tolerance": 2, "cuts_per_step": 1, "step_seconds": 5, "max_seconds": 600, "ladder": [0, 5, 5, 10]},
    ("detectors", "required_apps"): {"apps": ["lua/hlh_banners"], "mode": "warn"},
}
EXTRA = [   # lists and combinations the field-by-field sweep cannot make
    ("detectors", {"cuts": {"tolerance": 0, "cuts_per_step": 1, "step_seconds": 1, "max_seconds": 1}}),   # no ladder (legacy notices)
    ("detectors", {"cuts": {"tolerance": 1000, "cuts_per_step": 100, "step_seconds": 60, "max_seconds": 600, "ladder": [0]}}),
    ("detectors", {"cuts": {"tolerance": 3, "cuts_per_step": 2, "step_seconds": 5, "max_seconds": 60, "ladder": [0, 5, 5, 10, 10, 15, 15, 20, 30, 60]}}),
    ("detectors", {"cuts": {"tolerance": 3, "cuts_per_step": 2, "step_seconds": 5, "max_seconds": 60, "ladder": [0, 5, 5, 10, 10, 15, 15, 20, 30, 60], "dt_fixed_s": 600}}),
    ("detectors", {"required_apps": {"apps": [f"lua/app{i}" for i in range(10)], "mode": "kick"}}),
    ("detectors", {"mandatory_pit": {"from_lap": 1000, "to_lap": 0, "require_tyres": False, "require_fuel": True, "min_fuel_l": 500, "two_compounds": True, "unserved_s": 600, "min_stops": 50, "min_pit_s": 600}}),
    ("detectors", {"mandatory_pit": {"from_lap": 5, "to_lap": 5}}),
    ("detectors", {"flags": {k: "off" for k in ("yellow", "blue", "black", "meatball", "red", "white")}}),
    ("neutralization", {"mode": "shadow", "default_mode": "FCY", "mode_by_category": {"gt3": "VSC", "formula": "FCY"}}),
    ("neutralization", {"mode": "off"}),
]


def _nested(path, value):
    out = value
    for k in reversed(path):
        out = {k: out}
    return out


def _server():
    return api.post(f"{V}/servers", json={"name": "rules"}).json()["id"]


def _rc_with(rules: dict, seed: int):
    rnd = random.Random(seed)
    rc = m.RaceControl({"session_type": 3, "track": "imola", "track_config": ""})
    rc.neutralization_rule = rules["neutralization"]
    t = rc.clock.time()
    vsc = rules.get("vsc") or {}
    for i in range(160):
        t += rnd.uniform(0.1, 4)
        c = rnd.randint(1, 5)
        op = rnd.choice(["flag", "pen", "pit_in", "pit_out", "cuts", "lap", "snap", "red", "green", "contact", "pitspeed", "damage", "black", "stopgo"])
        try:
            if op == "flag":
                rc.set_flag(rnd.choice(["yellow", "vsc", "fcy", "green", "white"]), pace_kmh=rnd.choice([None, 60, 80]), now=t)
            elif op == "pen":
                rc.add_penalty(c, rnd.randint(1, 3))
            elif op == "pit_in":
                rc.report_pit(c, True, now=t, kmh=rnd.choice([0.0, 30.0, 60.0]))
            elif op == "pit_out":
                rc.report_pit(c, False, now=t)
            elif op == "cuts":
                rc.add_cuts(c, rnd.randint(1, 3), True, rules.get("cut"), f"7656119900000000{c}")
            elif op == "lap":
                rc.lap_done(c, 90000 + rnd.randint(0, 5000), rnd.choice([0, 0, 1]), rnd.randint(1, 5), t, f"7656119900000000{c}")
            elif op == "snap":
                rc.snapshot(now=t)
            elif op == "red":
                rc.set_red(rnd.choice([True, False]), now=t)
            elif op == "green":
                rc.take_green()
            elif op == "contact":
                rc.contact(t, c, rnd.choice([None, 1, 2, 3]), 20.0)
            elif op == "pitspeed":
                rc.pit_speed(c, rnd.choice([40.0, 90.0, 130.0]), t, f"7656119900000000{c}")
            elif op == "damage":
                rc.damage_report(c, rnd.choice([0, 50, 90]), t)
            elif op == "black":
                rc.show_black(c)
            elif op == "stopgo":
                rc.add_stopgo(c, rnd.choice([5, 10, 20]))
        except ValueError:
            pass   # (a refusal with a reason is an answer)
    return rc


def _sweep(model: type[BaseModel], scope: str):
    sid = _server()
    n = ok = refused = 0
    work = [(path, value, None) for path, value in variants_of(model)] + [((), None, extra) for sc, extra in EXTRA if sc == scope]
    for path, value, extra in work:
        if extra is not None:
            body, path = {scope: extra}, (next(iter(extra)),)
        else:
            base = BASES.get((scope, path[0]))
            whole = _nested(path[1:], value) if len(path) > 1 else value
            if base is not None and len(path) > 1:
                whole = {**base, **whole} if isinstance(whole, dict) else whole
            body = {scope: {path[0]: whole}}
        r = api.patch(f"{V}/servers/{sid}/rules", json=body)
        assert r.status_code in (200, 422), f"{scope} {path}={value!r} {extra}: HTTP {r.status_code} {r.text[:200]}"
        if (scope, path) in {("detectors", ("cuts",))} and extra is not None:
            assert r.status_code == 200, f"a valid cut rule was refused: {extra} {r.text[:200]}"
        n += 1
        if r.status_code == 422:
            refused += 1
            continue
        ok += 1
        league.invalidate_rule_cache(sid)
        rules = league.effective_rules(sid)
        assert {"cut", "give_back", "drs", "flag_rules", "flag_modes", "neutralization"} <= set(rules), f"{scope} {path}={value!r}"
        m._cut_dues_pending.clear(); m._flag_dues_pending.clear(); m._drs_dues_pending.clear()
        _rc_with(rules, seed=n)
        api.patch(f"{V}/servers/{sid}/rules", json={"reset": [f"{scope}.{path[0]}"]})   # back to the defaults for the next field
    assert ok > 5, f"{scope}: only {ok} of {n} values were accepted: the sweep is not testing much"
    return n, ok, refused


def test_every_detector_rule_is_saved_or_refused_and_the_race_control_lives_with_it():
    n, ok, refused = _sweep(Detectors, "detectors")
    assert n > 40, n


def test_every_neutralization_rule_is_saved_or_refused_and_the_race_control_lives_with_it():
    n, ok, refused = _sweep(Neutralization, "neutralization")
    assert n > 20, n


@pytest.mark.parametrize("preset", ["nascar-cup", "vrl-base", "formula", "gt", "wec"])
def test_every_preset_builds_its_rules_and_runs(preset):
    sid = _server()
    assert api.patch(f"{V}/servers/{sid}/rules", json={"preset": preset}).status_code == 200
    league.invalidate_rule_cache(sid)
    _rc_with(league.effective_rules(sid), seed=hash(preset) % 1000)
