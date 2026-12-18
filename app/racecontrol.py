"""Race control: the director's flag, the virtual safety car (VSC) and drive-throughs to serve, for the CSP hub script on every client (app/live/racecontrol.py).

  GET    /servers/{id}/race-state               what the hub reads (the website serves it as /api/csp/state): the website's token (role reporter) and everyone above
  POST   /servers/{id}/race-control/pit         {car_id, name, pit}: the hub of a car says whether it is in the pit lane (a VSC exemption; reporter and above)
  POST   /servers/{id}/race-control             {flag: green|yellow|vsc|fcy|white|checkered, ...}: the director (steward). A yellow is only a flag; a `vsc` or `fcy` needs pace_kmh and may carry
                                                grace_s (20), tolerance_kmh (5) and penalty {kind: none|pits, laps}
  POST   /servers/{id}/race-control/penalties   {car_id, laps}: a drive-through to serve, the game enforces it (steward)
  DELETE /servers/{id}/race-control/penalties/{pid}
  POST/PATCH /servers/{id}/race-control/nascar {total, stages?: cumulative ends, shares?: positive weights, next_delay_min?: integer 0..60} (steward): arm; total=0 disarms.
An armed engine accepts distance changes through set_total; explicit stages reject distance changes. Stage definitions stay frozen otherwise.
The NEXT_SESSION delay starts at 10 min and can be edited atomically with total, armed or disarmed; omitted/null keeps it. The same total allows a delay-only edit even after the finish.
The leaderboard maximum feeds NASCAR; director flags feed it once. Engine flags never reenter it. At the finish connected cars cross once more
(the triggering car has already crossed), or 90 s elapse; the monitor calls done and captures the delay in next_at (0 sends NEXT_SESSION immediately, once).
Later delay edits do not move an existing next_at. race-state adds nascar (snapshot with next_delay_min, or null) and always nascar_next_delay_min at the root.
Everything is in memory in one process; session_info preserves the engine, new_session resets it (a race with a preset's nascar block arms a fresh engine). Every state change raises rev.
Each change is also said on screen: `notices` in the race state (the hub draws them; there is no chat line any more). The state is in memory and goes with the server or the session. `monitor_forever` (started by the app's
lifespan) watches a VSC: it samples the speeds and judges the drivers when the grace ends.
"""

from __future__ import annotations

import asyncio
import json
import math
import logging
import os
import random
import re
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from app import endurance
from app import anticheat_action, metrics, sessionswitch, setupcheck, supervisor
from app.services import server_service
from app.auth import CurrentUser, require, require_any
from app.config import settings
from app.db import SessionDep, engine
from app.models import GiveBackDue, LeagueMember, LiveDue, NeutralDue, Server, Setting
from app.results import unsaved_race_finish, CONTACTS_SUFFIX, FINISH_SUFFIX, PACE_SUFFIX, STAGES_PENDING, STAGES_SUFFIX, claim_orphan, pending_is_unclaimed
from app.ladder import STOPGO_MAX_S, describe
from app.live import acsp, fieldrec, raceaudit
from app.live.nascar import CAUTION, DRAINING, MAX_SHARE, MAX_SHARES, MAX_TOTAL
from app.live.racecontrol import RaceControl, GRACE_DEFAULT, GRACE_MAX, GRACE_MIN, LAPS_MAX, NEXT_SESSION_DELAY, PACE_CAR_KMH, PACE_MAX, PACE_MIN, RACE_TYPE, TOL_DEFAULT, TOL_MAX, _lock, flag_rules_of, flag_rules_peek, flag_rules_stale, cut_rule_of, drs_rule_of, drs_rule_peek, drs_rule_stale, flag_modes_of, flag_modes_peek, flag_modes_stale, give_back_rule_of, give_back_rule_peek, give_back_rule_stale, speed_kmh, state_of
from app.servers import _get

log = logging.getLogger("acmanager.racecontrol")
# the hub's token is the lowest role: it reads the state and reports its pit-lane status, nothing else of the manager
state_router = APIRouter(prefix="/servers/{server_id}", tags=["race-control"], dependencies=[Depends(require_any("reporter", "driver", "steward", "admin"))])
control_router = APIRouter(prefix="/servers/{server_id}/race-control", tags=["race-control"], dependencies=[Depends(require("steward"))])

SAY = {"green": "BANDERA VERDE: se reanuda la carrera", "yellow": "BANDERA AMARILLA: sin adelantar", "white": "BANDERA BLANCA: última vuelta", "checkered": "BANDERA DE CUADROS"}
# the flags a director shows by hand to one driver (`car_id`) or to everybody: only a notice on the hub's screen, they change no rule or penalty (the website gives each its banner by text: OPR WP/banner_i18n.py)
FLAG_NOTICES = {"blue": "BANDERA AZUL: deja pasar al más rápido", "bw-warning": "BANDERA NEGRA Y BLANCA: advertencia de conducta",
                "meatball": "BANDERA NEGRA CON DISCO NARANJA: problema mecánico, entra a boxes", "black": "BANDERA NEGRA: entra a boxes",
                "yellow-double": "DOBLE AMARILLA: peligro en pista, prepárate para parar", "red": "BANDERA ROJA: vuelve a boxes",
                "track-limits": "LÍMITES DE PISTA: aviso por salirte de la pista"}
PER_DRIVER = ("blue", "bw-warning", "meatball", "black", "track-limits")   # these are for somebody: a flag to everybody would be a mistake
MONITOR_EVERY = 0.25   # s; ACSP positions arrive about every 0.2 s


class PenaltyCfg(BaseModel):
    kind: Literal["none", "pits"] = "pits"
    laps: int = Field(default=3, ge=1, le=LAPS_MAX)
    warnings: int = Field(default=2, ge=1, le=5)      # a VSC by sectors: red sectors in a row that make a breach (the first one: the drive-through; as many more: the severe level)
    severe_s: int = Field(default=10, ge=0, le=60)    # the severe penalty in seconds added to the race result (a proposal for the director); 0 = none. The FCY uses it for who did not respect the delta when the green comes


class FlagIn(BaseModel):
    flag: Literal["green", "yellow", "vsc", "fcy", "white", "checkered"]
    pace_kmh: int | None = Field(default=None, ge=PACE_MIN, le=PACE_MAX)   # a VSC only (a yellow is only a flag)
    grace_s: int | None = Field(default=None, ge=GRACE_MIN, le=GRACE_MAX)   # a VSC: seconds every driver gets to slow down by themselves (not said = the server's rule, `vsc.grace_s`)
    tolerance_kmh: int | None = Field(default=None, ge=0, le=TOL_MAX)         # a VSC: km/h over the pace that are forgiven when the grace ends (not said = the server's)
    penalty: PenaltyCfg | None = None                                         # a VSC: what whoever is still over gets (not said = the server's)


class PenaltyIn(BaseModel):
    car_id: int = Field(ge=0, le=255)
    kind: Literal["dt", "time", "stopgo"] = "dt"   # dt = the drive-through (what old panels send: no kind); time = +`seconds` on the race result; stopgo = stand still `seconds` in the pit lane (else +`seconds` on the result)
    laps: int = Field(default=3, ge=1, le=LAPS_MAX)   # dt: laps to serve it
    seconds: int = Field(default=0, ge=0, le=600)   # time: the seconds added to the result
    reason: str = Field(default="", max_length=120)


class PitIn(BaseModel):
    car_id: int = Field(ge=0, le=255)
    name: str = Field(max_length=80)
    pit: bool
    tyres: bool | None = None   # (pit = false, the rule `mandatory_pit`: what the driver's own hub measured in the stop; client evidence)
    fuel: float | None = Field(default=None, ge=0, le=500)   # litres added
    cfrom: int | None = Field(default=None, ge=0, le=50)   # tyre compound index before / after
    cto: int | None = Field(default=None, ge=0, le=50)
    cname: str | None = Field(default=None, pattern=r"^[A-Za-z0-9+-]{1,8}$")   # the short name of that compound («M», «SV»), for the live board; no name = the index
    lane: int | None = Field(default=None, ge=1, le=3_600_000)   # ms between entering and leaving the pit lane, by the hub's clock (the live board's LastPitTimeMs)
    svc: bool = False   # (pit = true) the car is being serviced right now (CSP: refuelling / changing tyres / repairing): that time does not count for a stop and go


def _live(server_id: int):
    inst = supervisor.get(server_id)
    return inst if inst and inst.running and inst.acsp else None


def _name(inst, car_id: int) -> str:
    return inst.acsp.cars.get(car_id, {}).get("driver_name") or f"#{car_id}"


def caution_tick(now: float) -> None:
    """The caution procedures of every running server (nobody passes, the free pass lost to the pits). Runs in the monitor, on the event loop that also feeds the field."""
    for inst in supervisor.live():
        rc = state_of(inst.server_id, True, inst.acsp.session)
        if not rc or not rc.caution:
            continue
        speeds = {i: s for i, c in inst.acsp.cars.items() if (s := speed_kmh(c)) is not None}
        field = inst.acsp.field.snapshot()
        actions = rc.caution_tick(field, speeds, now)
        if actions:
            nascar_actions(inst.server_id, rc, actions)
        line_up_notices(inst, rc, field)


def line_up_notices(inst, rc, field: dict) -> None:
    """Under a caution of a race, every server (NASCAR or not): each driver is told his place in the frozen order and BEHIND WHOM he has to be (it updates when the car ahead goes into the pits), and a car that lines up
    behind the pace car before the leader has reached it is told to pass it and form behind the right car. Notices only: a text is said again only when it changes."""
    with _lock:   # (one step: a green that comes in between would clear the notices and these would be put back after it)
        order, early = rc.line_up(field)
        if not rc.caution:
            return
        texts: dict[str, tuple[int, str]] = {}
        order = [c for c in order if c in inst.acsp.cars]   # (a car that left the server is not in the line)
        grid = bool(rc.caution.keep_frozen)   # (the restart of a red flag: the grid, in rows of two: the odd places on the pole's side, the even ones on the other)
        for i, car in enumerate(order):
            slot = f" · FILA {i // 2 + 1} · {'LADO DE LA POLE' if i % 2 == 0 else 'LADO CONTRARIO'}" if grid else ""
            texts[f"order-{car}"] = (car, f"ORDEN CONGELADO: P{i + 1}{slot} · LÍDER" if i == 0 else f"ORDEN CONGELADO: P{i + 1}{slot} · detrás de {_name(inst, order[i - 1])}")
        for car, behind in early.items():
            if car in inst.acsp.cars and behind in inst.acsp.cars:
                texts[f"form-{car}"] = (car, f"PASA AL PACE CAR: ponte detrás de {_name(inst, behind)}")
        for tag, (car, text) in texts.items():
            if rc.line_told.get(tag) != text:
                rc.line_told[tag] = text
                _say(rc, text, "race", car, hold=tag)
        for tag in [t for t in rc.line_told if t not in texts]:
            del rc.line_told[tag]
            rc.drop_hold(tag)


def _due_row(inst, car: int, creditors: list[int], seconds: int, now: float, by: str = "auto", owner: str | None = None) -> dict | None:
    """What is saved for a driver who did not give the places back: None when there is no driver to write it for (the car has no Steam ID, or the slot changed hands since the obligation opened)."""
    info = inst.acsp.cars.get(car) or {}
    guid = str(owner or info.get("driver_guid") or "")
    if not guid or (owner and info.get("driver_guid") and str(info["driver_guid"]) != owner):
        log.warning("give-back: car %s has no Steam ID, or its driver changed: no penalty written", car)
        return None
    return {"server_id": inst.server_id, "driver_guid": guid, "driver_name": info.get("driver_name") or "", "ts": now, "seconds": seconds, "created_by": by,
            "creditors": ", ".join(_name(inst, b) for b in creditors)}


def _due_notices(inst, rc, car: int, seconds: int) -> None:
    _say(rc, f"PENALIZACIÓN +{seconds} s: ventaja fuera de pista", "penalty", car)


_unsaved_dues: list[dict] = []   # penalties that fell due and could not be written yet: tried again at every tick
MAX_UNSAVED_DUES = 1000


def _flag_messages(inst, rc) -> None:
    """Tell the drivers what the flags cost them (offences) and who they must give a place back to (a yellow). The discs, the black and the red flags are not notices: the hub draws them from its own state."""
    for o in rc.take_flag_messages():
        car, kind, step = o["car"], o.get("kind"), o.get("step")
        if o["msg"] == "yellow_open" and o["live"]:
            names = ", ".join(_name(inst, c) for c in o["passed"])
            secs = o["seconds"]
            _say(rc, f"ADELANTASTE BAJO AMARILLA: devuelve la posición a {names} · {secs} s", "flag", car)
        elif o["msg"] == "dt_stop":
            _say(rc, "DRIVE-THROUGH PENDIENTE: una parada no cuenta · pasa por boxes sin detenerte", "penalty", car)
        elif o["msg"] != "offence":
            continue
        elif kind == "blue":
            _say(rc, f"PENALIZACIÓN: no cediste el paso a la bandera azul · {describe(step, o['laps'])}", "penalty", car)
        elif kind == "yellow":
            _say(rc, f"PENALIZACIÓN: adelantar bajo bandera amarilla · {describe(step, o['laps'])}", "penalty", car)
        elif kind == "pitspeed":
            how = "drive-through" if step == 0 else describe(step, o["laps"])
            _say(rc, f"PENALIZACIÓN: exceso de velocidad en boxes · {o.get('kmh', '?')} km/h, límite {o.get('limit', '?')} · {how}", "penalty", car)   # (from the flag ledger)
        elif kind == "long_pit":
            _say(rc, f"PENALIZACIÓN: saliste antes de cumplir el long pit · drive-through ({o['laps']} vueltas)", "penalty", car)
        elif kind == "mandatory_pit":
            how = "drive-through" if step == 0 else describe(step, o["laps"])
            _say(rc, f"PENALIZACIÓN: no hiciste la parada obligatoria · {how}", "penalty", car)
        elif kind == "meatball":
            _say(rc, f"PENALIZACIÓN: no reparaste el daño en boxes · drive-through ({o['laps']} vueltas)", "penalty", car)
        elif kind == "black":
            _say(rc, "DESCALIFICADO: ignoraste la bandera negra", "penalty", car)
            if str((inst.acsp.cars.get(car) or {}).get("driver_guid") or "") in rc.disqualified:   # (a race: out of the server; if he connects again acsp.py kicks him again)
                inst.acsp.send(acsp.encode_kick_user(car))


def blue_stale_servers() -> list[int]:
    """Servers in a race whose cached blue-flag rule has to be read again (a worker thread does it: never the event loop)."""
    return [i.server_id for i in supervisor.live() if _sanctioned(i) and flag_rules_stale(i.server_id)]


def dues_pending(kind: str) -> bool:
    """Whether save_<kind>_dues ('cut' | 'flag' | 'drs') has anything to write."""
    from app.live import racecontrol as live
    return bool(getattr(live, f"pending_{kind}_dues")() or getattr(live, f"pending_{kind}_served")())


def save_flag_dues() -> None:
    from app.live.racecontrol import acknowledge_flag, pending_flag_dues, pending_flag_served
    from app.stewards.auto import stage_flag_dues
    served, rows = pending_flag_served(), pending_flag_dues()   # (served first: its row was queued before it, so the rows read next hold it unless it is already saved)
    if not rows and not served:
        return
    with Session(engine) as s:
        stage_flag_dues(s, rows, served)
        s.commit()
    acknowledge_flag(rows, served)
    for row in rows:
        raceaudit.record(row["server_id"], "flag_due_saved", due=row, executed=True)


def drs_stale_servers() -> list[int]:
    """Servers in a driving session whose cached DRS rule has to be read again (the monitor does it in a worker thread: never on the event loop)."""
    return [i.server_id for i in supervisor.live() if (i.acsp.session or {}).get("session_type") in (1, 2, RACE_TYPE) and drs_rule_stale(i.server_id)]


def drs_tick(now: float) -> None:
    """The DRS state of every session that has the rule on (a race: all of it; practice and qualifying: only the rain): the leader's laps and how wet the track is go in, the state the hubs read comes out (RaceControl.drs_tick). Event loop, no database."""
    for inst in supervisor.live():
        session = inst.acsp.session
        if (session or {}).get("session_type") not in (1, 2, RACE_TYPE):
            continue
        rule = drs_rule_peek(inst.server_id)
        rc = state_of(inst.server_id, True, session, create=bool(rule))
        if not rc:
            continue
        laps = max((s.completed_laps if s.completed_laps is not None else int(max(s.progress, 0)) for c, s in inst.acsp.field.samples().items() if c != rc.pace_car), default=0)
        rc.drs_tick(rule, now, laps, inst.director.signal if inst.director else None)


def give_back_stale_servers() -> list[int]:
    """Servers in a race whose cached rule has to be read again (done by the monitor in a worker thread: never on the event loop)."""
    return [i.server_id for i in supervisor.live() if (i.acsp.session or {}).get("session_type") == RACE_TYPE and give_back_rule_stale(i.server_id)]


SANCTIONED = (1, 2, RACE_TYPE)   # practice, qualifying and race: the rules sanction in every session (the blue flag, the DRS and the give-back are race matters, see RaceControl._is_race)


def _sanctioned(inst) -> bool:
    return (inst.acsp.session or {}).get("session_type") in SANCTIONED


def flag_modes_stale_servers() -> list[int]:
    """Servers in a race whose cached modes of the automatic flags have to be read again (in a worker thread, like the give-back rule)."""
    return [i.server_id for i in supervisor.live() if _sanctioned(i) and flag_modes_stale(i.server_id)]


def give_back_tick(now: float) -> list[dict]:
    """The advantage gained off the track of every race that has the league's rule on: reads the cars (positions, speeds), says who is no longer in debt, and returns the penalties that fell due (rows
    for `GiveBackDue`, saved off the event loop by the caller). Runs in the monitor, on the event loop that also feeds the field."""
    rows: list[dict] = []
    for inst in supervisor.live():
        session = inst.acsp.session
        if (session or {}).get("session_type") != RACE_TYPE:
            continue
        rule = give_back_rule_peek(inst.server_id)
        rc = state_of(inst.server_id, True, session, create=bool(rule))
        if not rc:
            continue
        rc.gb_rule = rule
        speeds = {i: s for i, c in inst.acsp.cars.items() if (s := speed_kmh(c)) is not None}
        events = rc.give_back_tick(inst.acsp.field.snapshot(), speeds, now)
        rc.gb_names = {c: info.get("driver_name") or "" for c, info in inst.acsp.cars.items()}
        for ob in rc.give_back_view(now)["obligations"]:   # (a slot that changed hands: the new driver owes nothing)
            owner, cur = rc.gb_owner.get(ob["id"]), (inst.acsp.cars.get(ob["car"]) or {}).get("driver_guid")
            if owner and cur and str(cur) != owner:
                rc.give_back_forgive(ob["id"])
        for ev in events:
            ob = ev[1]
            if ev[0] == "open":
                guid = (inst.acsp.cars.get(ob["car"]) or {}).get("driver_guid")
                if guid:
                    rc.gb_owner[ob["id"]] = str(guid)
                log.info("give-back: server %s car %s owes the place to %s (until %ss)", inst.server_id, ob["car"], sorted(ob["creditors"]), rule["window_s"] if rule else "?")
                continue
            owner = rc.gb_owner.pop(ob["id"], None)
            if ev[0] == "cleared" and ev[2] == "returned":
                _say(rc, "POSICIÓN DEVUELTA ✓", "race", ob["car"])
            elif ev[0] == "due" and rule:
                row = _due_row(inst, ob["car"], sorted(ob["creditors"]), rule["seconds"], now, owner=owner)
                if row:
                    rows.append(row)
                    _due_notices(inst, rc, ob["car"], rule["seconds"])
    return rows


def save_dues(rows: list[dict]) -> None:
    """The penalties that fell due, written to the database (a worker thread: never the event loop). All or none."""
    with Session(engine) as s:
        for r in rows:
            s.add(GiveBackDue(**r))
        s.commit()
    for row in rows:
        raceaudit.record(row["server_id"], "give_back_due_saved", due=row, executed=True)


def neutral_rows_to_save() -> tuple[list[dict], list[dict]]:
    """(the VSC / FCY time penalties that can be written now, those that never can). Runs in the event loop (it reads the live cars): a due is written for the driver in the slot NOW only if the slot has the
    generation it had when the due was made; if the slot changed hands (or the server is gone) the due is dropped: it is never put on somebody else."""
    from app.live.racecontrol import pending_neutral_dues

    live = {i.server_id: i for i in supervisor.live()}
    save, drop = [], []
    for r in pending_neutral_dues():
        inst = live.get(r["server_id"])
        info = (inst.acsp.cars.get(r["car"]) or {}) if inst else {}
        guid = str(info.get("driver_guid") or "")
        if inst and guid and inst.acsp.field.generation.get(r["car"], 0) == r["generation"]:
            save.append({**r, "driver_guid": guid, "driver_name": info.get("driver_name") or ""})
        else:
            drop.append(r)
    return save, drop


def announce_neutral(rows: list[dict]) -> None:
    """On the screens, once each (after the row is saved): what the severe level of a VSC / FCY costs, seconds that go straight onto the race result."""
    for r in rows:
        inst = next((i for i in supervisor.live() if i.server_id == r["server_id"]), None)
        rc = state_of(r["server_id"], True, inst.acsp.session) if inst else None
        if not rc:
            continue
        why = "sectores en rojo bajo VSC" if r["kind"] == "vsc" else "ritmo de FCY no respetado al volver a verde"
        _say(rc, f"SANCIÓN: +{r['seconds']} s al resultado · {why}", "penalty", r["car"])


def save_neutral_dues(rows: list[dict]) -> None:
    """The time penalties of VSC / FCY written to the database (a worker thread: never the event loop). A row that is already there (same server, flag, driver and level) is left as it is."""
    with Session(engine) as s:
        for r in rows:
            if s.exec(select(NeutralDue.id).where(NeutralDue.server_id == r["server_id"], NeutralDue.flag_id == r["flag_id"], NeutralDue.driver_guid == r["driver_guid"], NeutralDue.level == r["level"])).first():
                continue
            s.add(NeutralDue(server_id=r["server_id"], flag_id=r["flag_id"], driver_guid=r["driver_guid"], driver_name=r["driver_name"], ts=r["ts"], kind=r["kind"], level=r["level"], seconds=r["seconds"], reason=r["reason"]))
        s.commit()
    for r in rows:
        raceaudit.record(r["server_id"], "neutral_due_saved", due=r, executed=True)


def save_cut_dues() -> None:
    from app.live.racecontrol import pending_cut_dues, acknowledge_cut_dues, pending_cut_served, acknowledge_cut_served
    from app.stewards.auto import stage_cut_dues
    served = pending_cut_served()   # (first: a served key's row was queued before it, so the rows read next hold it unless it is already saved)
    rows = pending_cut_dues()
    if not rows and not served:
        return
    with Session(engine) as s:
        stage_cut_dues(s, rows, served)
        s.commit()
    acknowledge_cut_dues(rows)
    acknowledge_cut_served(served)
    for row in rows:
        raceaudit.record(row["server_id"], "cuts_due_saved", due=row, executed=True)


def save_drs_dues() -> None:
    from app.live.racecontrol import acknowledge_drs, pending_drs_dues, pending_drs_served
    from app.stewards.auto import stage_drs_dues
    served, rows = pending_drs_served(), pending_drs_dues()   # (served first: its row was queued before it, so the rows read next hold it unless it is already saved)
    if not rows and not served:
        return
    with Session(engine) as s:
        stage_drs_dues(s, rows, served)
        s.commit()
    acknowledge_drs(rows, served)
    for row in rows:
        raceaudit.record(row["server_id"], "drs_due_saved", due=row, executed=True)


def slot_of(cars: dict, steam_id: str) -> int | None:
    """Where the driver with that SteamID sits (None: not on the server)."""
    return next((i for i, c in cars.items() if steam_id and (c.get("driver_guid") or "") == steam_id), None)


_pace_seen: dict[int, set[str]] = {}   # {server_id: who the panel had as pace car in the session being played}, until claim_pace files it


def pace_car_check() -> None:
    """The pace car is a driver: its slot follows him when he connects or reconnects, and it is empty while he is away (he stays named, so he is the pace car again when he comes back)."""
    for inst in supervisor.live():
        want = getattr(inst, "pace_steam_id", None)   # the pace car the event / preset names: put once, then the director's choices stand
        rc = state_of(inst.server_id, True, inst.acsp.session, create=bool(want))
        if rc and want:
            inst.pace_steam_id = None
            rc.set_pace_car(slot_of(inst.acsp.cars, want), getattr(inst, "pace_kmh", None) or PACE_CAR_KMH, want)   # (the session's speed, 120 when it says none)
        if rc and rc.pace_guid:
            rc.follow_pace_driver(slot_of(inst.acsp.cars, rc.pace_guid))
            _pace_seen.setdefault(inst.server_id, set()).add(rc.pace_guid)
        if getattr(inst.acsp, "rolling_pending", False):   # the race began without its pace car (it connected late, e.g. the bot reconnecting after a restart)
            a = inst.acsp
            lights = max(a.session_t0, a.session_started + ((a.session or {}).get("wait_time") or 0))   # (acServer's clock puts the lights after the wait; the wait itself if a clock read said 0)
            if rc is None or time.time() >= lights:   # (the lights are out: the standing start stands)
                inst.acsp.rolling_pending = False
                log.info("server %s: the pace car did not arrive before the lights, standing start", inst.server_id)
            elif rolling_start(rc, inst.acsp.cars):
                inst.acsp.rolling_pending = False
                log.info("server %s: the pace car arrived after the race began, rolling start", inst.server_id)


_NR: dict = {"t": -1e9, "guids": frozenset()}


def _non_racing_guids(now: float) -> frozenset:
    """SteamIDs of every league's cars that do not race (director, caster, pace car), read at most every 30 s."""
    if now - _NR["t"] > 30:
        try:
            with Session(engine) as db:
                _NR["guids"] = frozenset(db.exec(select(LeagueMember.guid).where(LeagueMember.non_racing)).all())
        except SQLAlchemyError:
            log.exception("non-racing roster")
        _NR["t"] = now
    return _NR["guids"]


def incident_tick(now: float) -> None:
    """Applied neutralization decisions, plus the existing NASCAR proposals."""
    from app.league import neutralization_rule_cached

    for inst in supervisor.live():
        rule = neutralization_rule_cached(inst.server_id) or {"mode": "off"}
        rc = state_of(inst.server_id, True, inst.acsp.session, create=rule.get("mode", "off") != "off" or fieldrec.enabled(inst.server_id))
        if not rc:
            continue
        if rc.nascar and rule.get("mode", "off") != "off":
            rule = {**rule, "mode": "off"}   # (a NASCAR race has its own cautions: the automatic VSC/FCY and its green never touch it)
        if rc.neutralization_rule != rule:
            rc.audit("mode_change", previous=rc.neutralization_rule, rule=rule, executed=True)
        rc.neutralization_rule = rule
        rc.audit_guids = {i: c.get("driver_guid") for i, c in inst.acsp.cars.items()}
        out = _non_racing_guids(now)   # (the director and the caster are not racing: their stops are no incident)
        mono = time.monotonic()
        stamps = inst.acsp.field.stamp
        speeds = {i: s for i, c in inst.acsp.cars.items()
                  if (s := speed_kmh(c)) is not None and (c.get("driver_guid") or "") not in out
                  and i in stamps and 0 <= mono - stamps[i] <= 3}
        rc.neutralization_excluded = {i for i, c in inst.acsp.cars.items() if (c.get("driver_guid") or "") in out}
        race = (inst.acsp.session or {}).get("session_type") == 3
        rc.race_t0 = inst.acsp.session_t0 if race else 0.0   # (acServer's own clock: the lights of this race)
        rc.track_len = inst.acsp.length.metres()
        radius = rule.get("pit_anchor_m", 10)
        rc.boxed = {i for i, c in inst.acsp.cars.items() if (v := speed_kmh(c)) is not None and v < 10 and inst.acsp.in_box(c.get("pos"), radius)}
        prop, actions = rc.incident_step(speeds, inst.acsp.field, now, connected=set(inst.acsp.cars))
        if rc.take_green(inst.acsp.field):
            _say(rc, SAY["green"], "flag")
        if prop:
            who = ", ".join(_name(inst, c) for c in prop["cars"])
            _say(rc, f"{prop['text']}: {who}" + (" · AMARILLA AUTOMÁTICA" if rc.auto_yellow else ""), "flag")
            nascar_actions(inst.server_id, rc, actions)


def autoflags_tick(now: float) -> None:
    """The blue flag and the danger warning of every server in a race, in SHADOW (decided and written down, shown to nobody). The director and the caster are not racing."""
    mono = time.monotonic()
    for inst in supervisor.live():
        if not _sanctioned(inst):
            continue
        rc = state_of(inst.server_id, True, inst.acsp.session, create=True)   # (a session always has its state: the judges of the flags need it; the blue flag needs the pace of its cars)
        if not rc:
            continue
        rc.rules = flag_rules_peek(inst.server_id)
        rc.audit_guids = {i: c.get("driver_guid") for i, c in inst.acsp.cars.items()}   # (who is in each slot NOW: a sanction needs a name, not only a number)
        out = _non_racing_guids(now)
        cars = {i: c for i, c in inst.acsp.cars.items() if (c.get("driver_guid") or "") not in out}
        stamps = inst.acsp.field.stamp
        speeds = {i: s for i, c in cars.items() if (s := speed_kmh(c)) is not None
                  and i in stamps and 0 <= mono - stamps[i] <= 3}
        samples = {c: s for c, s in inst.acsp.field.samples().items() if c in cars}
        modes = flag_modes_peek(inst.server_id) or {k: "live" for k in ("blue", "danger", "yellow", "meatball", "black", "red")}
        if rc.flag_modes != modes:
            rc.audit("flag_mode_change", previous=rc.flag_modes, modes=modes, executed=True)
        rc.flag_modes = modes   # (no fresh reading of the league: nothing live)
        rc.oval = inst.acsp.oval
        rc.shared_cars = inst.acsp.board.shared
        rc.autoflags_tick(samples, speeds, inst.acsp.length.metres(), mono, now)
        grid_boxes(inst, rc, speeds)
        for act in rc.formation_tick(samples, speeds):   # (an F1 rolling start: regroup on the grid, then the green; a NASCAR one returns nothing)
            if act[0] == "restart":
                grid_restart(inst, rc, act[1], act[2])
            elif act[0] == "regroup":
                _say(rc, "VUELTA DE FORMACIÓN COMPLETA: REAGRÚPATE EN LA PARRILLA", "flag")
            elif act[0] == "late":
                _say(rc, "SALIDA: no se espera más a los rezagados", "flag")
            elif act[0] == "green" and rc.formation_go():
                _say(rc, SAY["green"], "flag")
        rc.pace_adapt(samples, inst.acsp.length.metres())
        every = {i: s for i, c in inst.acsp.cars.items() if (s := speed_kmh(c)) is not None and i in stamps and 0 <= mono - stamps[i] <= 3}   # (the pace car is a non-racing guid: `speeds` leaves it out)
        fault = rc.pace_watch(samples, every, mono)   # (the pace car stuck or silent: sent to the pits by itself)
        if fault:
            _say(rc, "El pace car no avanza: vuelve a boxes automáticamente · la verde y el «to go» son del director" if fault == "stuck"
                 else "El pace car no responde: vuelve a boxes automáticamente · la verde y el «to go» son del director", "flag")   # (whole texts: the website translates them, OPR WP/banner_i18n.py)
        _pace_monitor(inst, rc, now)
        rc.yellow_tick(samples, speeds, mono, now)
        _flag_messages(inst, rc)
        models = {c: (info.get("car_model") or "") for c, info in cars.items()}
        for d in rc.pass_tick(samples, speeds, mono, now):
            if not d["applied"]:
                continue   # (the director's kill switch: only logged)
            if d["kind"] == "pass_open":
                names = ", ".join(_name(inst, c) for c in d["passed"])
                _say(rc, f"ADELANTASTE BAJO {d['flag'].upper()}: devuelve la posición a {names} · {d['seconds']} s", "flag", d["car"])
            elif d["kind"] == "pass_cleared":
                _say(rc, "POSICIÓN DEVUELTA ✓", "race", d["car"])
            else:
                pen = d["pen"]
                if pen["kind"] == "pits":
                    _say(rc, f"PENALIZACIÓN: adelantar bajo {d['flag'].upper()} · drive-through ({pen['laps']} vueltas)", "penalty", d["car"])
        for d in rc.pace_tick(samples, speeds, mono, now, models):
            if d.get("level") == 2:
                continue   # (the severe level is a time penalty: announced when it is saved, `announce_neutral`)
            if d["applied"]:   # (what the judge did, as it was when it did it: not re-read after the lock)
                pen = d["pen"]
                flag = d["flag"].upper()
                how = f"iba {abs(d['delta_s']):.2f} s más rápido de lo permitido" if d["kind"] == "delta" else f"{d['speed_kmh']} km/h"   # (the delta is the time ahead of the allowed pace: said in plain words)
                if pen["kind"] == "pits":
                    _say(rc, f"PENALIZACIÓN: no respetaste el ritmo de {flag} ({how}) · drive-through ({pen['laps']} vueltas)", "penalty", d["car"])


def _settle_stopgos(sess, rc) -> None:
    """The stop and gos that ended since the last look (served by the car, or lifted by the director): their `LiveDue` is closed (served / expired: no +N s on the result) and the driver is told. A stop and go
    that is never settled stays `due` and becomes +N s when the race is counted (app/stewards/auto.py live_penalties)."""
    for due_id, car, served in rc.take_stopgo_settled():
        due = sess.get(LiveDue, due_id)
        if due and due.state == "due":
            due.state = "served" if served else "expired"
            sess.add(due)
            sess.commit()
        _say(rc, "STOP & GO CUMPLIDO ✓" if served else "STOP & GO RETIRADO", "info", car)


def _say(rc, text: str, kind: str = "info", to: int = -1, hold: str | None = None) -> None:
    """What used to go to the chat now goes on the screen of every hub (race-state `notices`): it arrives with the flag itself, so it can never come before it."""
    rc.notify(text, kind, to, hold=hold)


_pace_logs: dict[int, "PaceLog"] = {}   # server id -> its pace car monitor (app/live/pacelog.py)


def _pace_monitor(inst, rc, now: float) -> None:
    """While the pace car leads, its real speed and sideways g go to the server's pace_log.jsonl (data for tuning the corner speed: nothing acts on it)."""
    from app.live.pacelog import PaceLog
    log = _pace_logs.get(inst.server_id) or _pace_logs.setdefault(inst.server_id, PaceLog(Path(settings.data_dir) / "instances" / str(inst.server_id) / "pace_log.jsonl"))
    vel = (inst.acsp.cars.get(rc.pace_car) or {}).get("velocity") if rc.pace_car is not None and rc.pace_out else None
    if vel and len(vel) >= 3:
        log.tick(now, rc.pace_live or rc.pace_car_kmh, (vel[0], vel[2]), rc.flag)
    else:
        log.idle()


GRID_RESTART_WAIT_S = 20.0   # s the NEW_SESSION of the F1 restart may take to come back (acServer answers RESTART_SESSION at once)


def _box_distance(inst, car: int) -> float | None:
    """Metres from `car` to its own grid box (learnt while the race waited for its lights), None when either is unknown."""
    info = inst.acsp.cars.get(car) or {}
    box, pos = inst.acsp.grid_boxes.get(str(info.get("driver_guid") or "")), info.get("pos")
    return math.hypot(pos[0] - box[0], pos[2] - box[2]) if box and pos and len(pos) >= 3 else None


def grid_boxes(inst, rc, speeds: dict[int, float]) -> None:
    """F1 start with grid boxes, one look: the real start is a RESTART_SESSION when the boxes are known; during the regroup a car standing in its own box is held there (its brakes, pit_hold)."""
    from app.live import racecontrol as live_rc
    rc.grid_restart = live_rc.FORMATION_MODE.get(inst.server_id) == "f1" and bool(inst.acsp.grid_boxes)
    if not (rc.grid_restart and rc.f1_phase() == "regroup"):
        if rc.grid_held or rc.grid_near:
            rc.grid_held, rc.grid_near = set(), {}
        return
    dist = {c: d for c in speeds if (d := _box_distance(inst, c)) is not None}
    rc.grid_near = {c: d <= live_rc.F1_GRID_NEAR_M for c, d in dist.items()}   # (a car whose position or box is unknown: the lap fraction)
    rc.grid_held = {c for c, d in dist.items() if speeds[c] < live_rc.F1_STILL_KMH and d <= live_rc.BOX_TOL_M}


def grid_restart(inst, rc, cars: list[int], pit_start: list[int] = ()) -> None:
    """The F1 field stands on the grid (or the regroup ran out of time): every car further than BOX_TOL_M from its own box gets GRID_BOX_PENALTY_S, the cars not in place or in the pits
    start from the pits (their hub sends them there before the lights: `pit_start` of the race state), then the race is restarted so the start is acServer's own (its lights, its grid). Once."""
    from app.live import racecontrol as live_rc
    if not rc.grid_restart_done():
        return
    for car in pit_start:
        guid = str((inst.acsp.cars.get(car) or {}).get("driver_guid") or "")
        if guid:
            inst.acsp.grid_pit_start.add(guid)
            _say(rc, "SALIDA DESDE BOXES: no estabas en tu cajón a tiempo", "race", car)
    for car in cars:
        d = _box_distance(inst, car)
        if d is None:
            log.info("grid box: car %s has no box or position: not judged", car)
        elif d > live_rc.BOX_TOL_M and rc.grid_box_due(car, d):
            _say(rc, f"PENALIZACIÓN: fuera de tu cajón de parrilla · +{live_rc.GRID_BOX_PENALTY_S} s", "penalty", car)
    idx = (inst.acsp.session or {}).get("session_index", (inst.acsp.session or {}).get("current_session_index"))
    inst.acsp.grid_restart_pending = (idx, time.time() + GRID_RESTART_WAIT_S)   # (its NEW_SESSION is the real start; if it never comes the race goes on under the formation's yellow: the director's green)
    inst.acsp.send(acsp.encode_restart_session())
    log.info("server %s: F1 field formed (%s cars): the race restarts for the real start", inst.server_id, len(cars))
    rc.audit("grid_restart", cars=cars, executed=True)


def _grid_box(server_id: int, inst) -> dict | None:
    """`grid_box` of the race state: {car id: [x, y, z]} the grid box of every car while an F1 formation with known boxes runs (the lap and the regroup); the hub draws only its own on the
    asphalt and nobody sees one once the start is given (the restarted session has no formation). None otherwise."""
    if not (inst and inst.acsp and inst.acsp.grid_boxes):
        return None
    rc = state_of(server_id, True, inst.acsp.session)
    if not (rc and rc.f1_phase() in ("lap", "regroup")):
        return None
    out = {}
    for car, info in inst.acsp.cars.items():
        box = inst.acsp.grid_boxes.get(str(info.get("driver_guid") or ""))
        if box:
            out[str(car)] = [round(v, 2) for v in box]
    return out or None


def _pit_start(server_id: int, inst) -> list[int] | None:
    """`pit_start` of the race state: the car ids that start from the pits after the F1 formation, while the restarted race waits for its lights (their hub sends them to the pits once). None otherwise."""
    a = inst.acsp if inst else None
    if not (a and a.grid_pit_start and (a.session or {}).get("session_type") == 3 and time.time() < a.session_t0 and not a.grid_restart_pending):
        return None
    return sorted(c for c, info in a.cars.items() if str(info.get("driver_guid") or "") in a.grid_pit_start) or None


def _pit_hold(server_id: int, inst) -> dict | None:
    """`pit_hold` of the race state: the cars the knockout qualifying holds in the pits, or the cars standing in their grid box in an F1 regroup (the hub keeps their brakes on). Every route that returns the race state carries it, the same way."""
    from app import knockoutlive, singlerunlive
    if not (inst and inst.acsp):
        return None
    rc = state_of(server_id, True, inst.acsp.session)
    if rc and rc.grid_held:
        return {"stage": 0, "cars": sorted(rc.grid_held)}
    from app import longpit
    return longpit.view(inst.acsp) or knockoutlive.hold_view(server_id, inst.acsp.session, inst.acsp.cars) or singlerunlive.hold_view(server_id, inst.acsp)   # (long pit is a race's, the other two a qualifying's)


@state_router.get("/race-state")
def race_state(server_id: int, sess: SessionDep) -> dict:
    _get(sess, server_id)
    inst = _live(server_id)
    rc = state_of(server_id, bool(inst), inst.acsp.session if inst else None)
    if inst and _sanctioned(inst):
        cut_rule_of(server_id)   # (refreshes the cached rules here, in a request thread: the snapshot and the monitor never touch the database)
        if rc:
            refresh_pit_limit(rc, server_id)
        give_back_rule_of(server_id)
    if rc and inst:
        refresh_zones(rc)
        refresh_blue(rc, inst)
    server = _get(sess, server_id)
    hold = _pit_hold(server_id, inst)
    pace_source = (server.session or {}).get("pace_source") or "real"   # (the pace bot reads it to know whether it should be on the server at all)
    teams = endurance.hub_view(server.session, inst.acsp.board.shared if inst else frozenset())
    if car := (server.session or {}).get("pace_bot_car"):
        teams["pace_bot_car"] = car   # (ops/pace_bot.py asks acServer for it: with pickup mode the car asked for decides the slot)
    if rc:
        return {**rc.snapshot(), **teams, "nascar_armed": armed_view(inst, server), "pit_hold": hold, "grid_box": _grid_box(server_id, inst), "pit_start": _pit_start(server_id, inst), "pace_source": pace_source}
    race = bool(inst) and _sanctioned(inst)   # (nothing has happened yet in this session, but the hub's counter already needs the rule: "CUTS 0/5")
    rule = cut_rule_of(server_id) if race else None
    return {**teams, "pace_source": pace_source, "nascar_armed": armed_view(inst, server), "pit_hold": hold, "grid_box": None, "pit_start": None, "start_hold": None, "cuts": {}, "cuts_rule": {k: rule[k] for k in ("cap", "max", "per", "step")} if rule else None, "drs": None, "pit_limit": None, "mandatory_pit": None, "obligations": [], "give_back_reviews": [], "rev": 0, "ts": 0, "running": bool(inst), "flag": "green", "red_ref": None, "pace_kmh": None, "penalties": [], "notices": [], "vsc_id": 0, "grace_left": 0,
                                     "tolerance_kmh": None, "vsc_penalty": None, "violations": [], "exempt": [], "nascar": None, "stopgo": [], "caution": None, "caution_eta": None, "proposal": None, "auto_yellow": True, "auto_pace": False, "zones": [], "sector_flags": [], "pacecar": None, "pace_steam_id": "", "nascar_next_delay_min": NEXT_SESSION_DELAY // 60}


@control_router.get("/autoflags")
def autoflags_view(server_id: int, sess: SessionDep) -> dict:
    """What the automatic blue flag and danger warning WOULD show (shadow: nobody sees them), and their last decisions: for the steward to judge them against the race before they go live."""
    _get(sess, server_id)
    inst = _live(server_id)
    rc = state_of(server_id, bool(inst), inst.acsp.session if inst else None)
    return rc.autoflags_view() if rc else {"blue": [], "danger": [], "unknown_length": False, "log": [], "pace": [], "auto_off": []}


@state_router.get("/race-state/auto")
def race_state_auto(server_id: int, slot: int, name: str, sess: SessionDep) -> dict:
    """The automatic flags (blue, danger) of ONE driver's screen: `{auto: {...} | null}`. The hub asks with its slot and its name (409 when that car is not that driver, like /pit); a driver sees only
    his own. Null unless the league set the type to `live`, the director has not switched it off and the look is fresh."""
    _get(sess, server_id)
    inst = _live(server_id)
    car = inst.acsp.cars.get(slot) if inst else None
    if not car or (car.get("driver_name") or "").strip().lower() != name.strip().lower():
        raise HTTPException(409, "that car is not that driver")
    generation = inst.acsp.field.generation.get(slot, 0)   # (taken WITH the name check: if the slot changes hands during the database read below, the new driver's flags do not go to this request)
    modes = flag_modes_of(server_id) or {}   # (refreshes the cached modes here, in a request thread; a failed reading shows nothing live)
    rc = state_of(server_id, True, inst.acsp.session)
    if rc:
        rc.hub_alive(slot)
    model = car.get("car_model") or ""
    return {"auto": rc.auto_for(slot, generation, time.monotonic(), modes, model) if rc else None, "live": rc.auto_live(modes) if rc else []}


class AutoOffIn(BaseModel):
    kind: Literal["blue", "danger", "pace", "pass", "neutralization"]
    off: bool


class PaceConfigIn(BaseModel):
    tolerance_kmh: int | None = Field(default=None, ge=0, le=TOL_MAX)
    penalty: PenaltyCfg | None = None


@control_router.post("/vsc-config")
def vsc_config(server_id: int, body: PaceConfigIn, sess: SessionDep) -> dict:
    """The director changes the tolerance and / or the penalty (drive-through laps) of the VSC / FCY being run; it counts from now on."""
    inst, _ = _control(server_id, sess)
    with _lock:
        rc = state_of(server_id, True, inst.acsp.session, create=True)
        try:
            rc.set_pace_config(body.tolerance_kmh, body.penalty.model_dump() if body.penalty else None)
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        return {"tolerance_kmh": rc.tolerance_kmh, "penalty": dict(rc.vsc_penalty)}


@control_router.post("/autoflags")
def autoflags_off(server_id: int, body: AutoOffIn, sess: SessionDep) -> dict:
    """The director's kill switch for one automatic flag: `off` forces it off at once (the screens lose it with the next question); it outlives the session."""
    inst, _ = _control(server_id, sess)
    with _lock:   # (the state is looked up INSIDE the lock: a session change in between would copy the switch to a new state and leave this one, which is dropped, changed)
        rc = state_of(server_id, True, inst.acsp.session, create=True)
        (rc.auto_off.add if body.off else rc.auto_off.discard)(body.kind)
        rc.audit("kill_switch", switch=body.kind, off=body.off, executed=True)
        return {"auto_off": sorted(rc.auto_off)}


@state_router.post("/race-control/pit", status_code=204)
def report_pit(server_id: int, body: PitIn, sess: SessionDep) -> None:
    """The hub of a car says whether it is in the pit lane (only used as a VSC exemption). 409 when that car is not that driver, like the track-limit reports."""
    _get(sess, server_id)
    inst = _live(server_id)
    car = inst.acsp.cars.get(body.car_id) if inst else None
    if not car or (car.get("driver_name") or "").strip().lower() != body.name.strip().lower():
        raise HTTPException(409, "that car is not that driver")
    rc = state_of(server_id, True, inst.acsp.session)
    if rc:
        rc.shared_cars = inst.acsp.board.shared   # (before the stop is judged: it is written under the car or under the driver)
        rc.report_pit(body.car_id, body.pit, kmh=speed_kmh(car), stop=body.model_dump(include={"tyres", "fuel", "cfrom", "cto", "cname", "lane"}, exclude_none=True) | {"guid": str(car.get("driver_guid") or "")}, svc=body.svc)
        _settle_stopgos(sess, rc)
        if body.pit and rc.pace_car_in and body.car_id == rc.pace_car:
            auto_green(server_id, rc, body.car_id)   # (alone on the track the pace car IS the restart: its arrival in the pits brings the green)


DRS_MIN_KMH = 60.0   # km/h below which the manager does not take a report of a car using DRS (parked, in the pits, spun, on the grid)


class DrsUseIn(BaseModel):
    car_id: int = Field(ge=0, le=255)
    name: str = Field(max_length=80)


@state_router.post("/race-control/drs-use", status_code=204)
def report_drs_use(server_id: int, body: DrsUseIn, sess: SessionDep) -> None:
    """The hub of a car says it is using DRS. Client evidence (like the cut counter): the manager decides with its own state (is DRS off now, was this driver already sanctioned in this period); 409 when that car is not that driver."""
    _get(sess, server_id)
    inst = _live(server_id)
    car = inst.acsp.cars.get(body.car_id) if inst else None
    if not car or (car.get("driver_name") or "").strip().lower() != body.name.strip().lower():
        raise HTTPException(409, "that car is not that driver")
    rc = state_of(server_id, True, inst.acsp.session)
    if (inst.acsp.session or {}).get("session_type") in (1, 2):   # practice / qualifying: no penalty, the lap is invalid (once per lap: the hub keeps reporting while it is open)
        if rc and rc.drs_closed(body.car_id, time.time()) and inst.acsp.board.invalidate_lap(body.car_id):
            _say(rc, "DRS CERRADO POR LLUVIA · VUELTA NO VÁLIDA", "info", body.car_id)
        return
    kmh = speed_kmh(car)
    if kmh is None or kmh < DRS_MIN_KMH:
        return   # (the report is client evidence anyone who knows the driver's name and slot can make up: the manager's own reading of the car must at least show one that could be using DRS)
    verdict = rc.drs_use(body.car_id, str(car.get("driver_guid") or ""), time.time()) if rc else None
    if verdict:
        laps = verdict["laps"]
        _say(rc, f"PENALIZACIÓN: DRS con el DRS inactivo · drive-through ({laps} vueltas)", "penalty", body.car_id)


class PitSpeedIn(BaseModel):
    car_id: int = Field(ge=0, le=255)
    name: str = Field(max_length=80)


@state_router.post("/race-control/pit-speed", status_code=204)
def report_pit_speed(server_id: int, body: PitSpeedIn, sess: SessionDep) -> None:
    """The hub of a car says it is over the pit-lane speed limit. Client evidence: the manager judges with its OWN reading of the car's speed (and the track's rule); 409 when that car is not that driver."""
    _get(sess, server_id)
    inst = _live(server_id)
    car = inst.acsp.cars.get(body.car_id) if inst else None
    if not car or (car.get("driver_name") or "").strip().lower() != body.name.strip().lower():
        raise HTTPException(409, "that car is not that driver")
    rc = state_of(server_id, True, inst.acsp.session)
    kmh = speed_kmh(car)
    if rc and kmh is not None:
        rc.pit_speed(body.car_id, kmh, time.time(), str(car.get("driver_guid") or ""))   # (the notice comes out of the flag ledger, `_flag_messages`)


def _gap_to(leader: dict, d: dict) -> dict:
    """{laps, ms}: how far behind the leader a driver is, in whole laps or in time at the same lap count (the sum of lap times: an approximation of the gap, good for the director's eye)."""
    laps = leader["TotalNumLaps"] - d["TotalNumLaps"]
    if laps > 0:
        return {"laps": laps, "ms": None}
    car_l, car_d = next(iter(leader["Cars"].values())), next(iter(d["Cars"].values()))
    return {"laps": 0, "ms": max(0, round((car_d["TotalLapTime"] - car_l["TotalLapTime"]) / 1_000_000))}   # (the board keeps times in ns units of its own: 1 ms = 1_000_000)


@control_router.get("/field")
def field_view(server_id: int, sess: SessionDep) -> dict:
    """The table of the director's «En vivo» tab: one row per connected driver in race order (best lap order outside a race) with gap, laps, best lap and what he has on him (drive-through, flags, disqualified,
    boxes). Positions and times come from the live board, the marks from the race control state."""
    inst, rc = _control(server_id, sess)
    for attempt in (0, 1):   # (the board is changed by the event loop while this worker reads it: a read that lands in the middle of a reset is read again)
        try:
            lb = inst.acsp.board.leaderboard()
            break
        except (IndexError, KeyError, RuntimeError):
            if attempt:
                raise HTTPException(503, "el tablero cambió mientras se leía: reintenta") from None
    race = lb.get("Type") == RACE_TYPE
    drivers = [d for d in lb["ConnectedDrivers"] if d["CarInfo"]["CarID"] != rc.pace_car]
    best = lambda d: (next(iter(d["Cars"].values()))["BestLap"] or 1 << 62)
    drivers.sort(key=(lambda d: d["Position"] or 999) if race else best)
    marks = rc.driver_marks(time.time())
    mp = marks.get("mpit")   # (the mandatory stop: None when this race has no such rule)
    rows = []
    for i, d in enumerate(drivers):
        car = d["CarInfo"]["CarID"]
        guid = d["CarInfo"]["DriverGUID"]
        lap = next(iter(d["Cars"].values()))
        flags = [k for k, on in (("dsq", guid in marks["dsq"]), ("black", guid in marks["black"]), ("meatball", guid in marks["meatball"]), ("bw", guid in marks["bw"]),
                                 ("dt", car in marks["dt"]), ("viol", car in marks["viol"]), ("boxes", car in marks["pits"])) if on]
        rows.append({"car_id": car, "driver_guid": guid, "name": d["CarInfo"]["DriverName"], "model": d["CarInfo"]["CarModel"], "position": i + 1, "laps": d["TotalNumLaps"],
                     "best_ms": round(lap["BestLap"] / 1_000_000) or None, "last_ms": round(lap["LastLap"] / 1_000_000) or None,
                     "gap": _gap_to(drivers[0], d) if race and i else None, "conduct": marks["conduct"].get(guid, 0), "flags": flags,
                     "mpit": None if mp is None or not guid else "charged" if guid in mp["charged"] else "made" if guid in mp["made"] else "pending"})   # (a sanction stays a sanction: a second compound fitted after it does not take it away)
    return {"race": race, "session": lb.get("Name", ""), "rows": rows, "mandatory_pit": mp["rule"] if mp else None}


class PitLimitIn(BaseModel):
    limit_kmh: int = Field(ge=0, le=300)   # 0 = no rule on this track
    tolerance_kmh: int = Field(default=5, ge=0, le=30)
    penalty_s: int = Field(default=0, ge=0, le=60)   # 0 = a drive-through; N = N seconds on the race result


@control_router.get("/pit-limit")
def get_pit_limit(server_id: int, sess: SessionDep) -> dict:
    """The pit-lane speed rule of this SERVER (Reglas del servidor, `detectors.pit`; limit 0 = none). It is the same for every track it runs."""
    from app import league
    _control(server_id, sess)
    return league.effective_rules(server_id)["pit"] or {"limit_kmh": 0, "tolerance_kmh": 5, "penalty_s": 0}


@control_router.put("/pit-limit")
def put_pit_limit(server_id: int, body: PitLimitIn, sess: SessionDep) -> dict:
    """Old panels and the live director: writes the server's rule (the same one PUT /rules writes) and takes effect at once, also during a race."""
    from app import league
    _, rc = _control(server_id, sess)
    s = _get(sess, server_id)
    rules = dict(s.rules or {})   # ponytail: read-modify-write of the whole rules JSON, like PUT /rules; two writers in the same few ms could lose one: a lock or a rules revision if it ever happens
    rules["detectors"] = {**(rules.get("detectors") or {}), "pit": body.model_dump()}
    s.rules = rules
    sess.add(s)
    sess.commit()
    league.invalidate_rule_cache(server_id)
    rc.pit_limit_gen += 1   # (a read that began before this is out of date)
    rc.pit_limit_at = -1e9   # (read again at the next state poll)
    return body.model_dump()


def refresh_pit_limit(rc, server_id: int) -> None:
    """The track's pit-lane rule into the state (a request thread: it reads the database, at most every 10 s)."""
    now = time.monotonic()
    if now - rc.pit_limit_at < 10.0:
        return
    rc.pit_limit_at = now
    gen = rc.pit_limit_gen
    from app import league
    limit = league.effective_rules(server_id)["pit"]
    entry = None
    session = rc.session_ref if isinstance(rc.session_ref, dict) else {}
    track, config = str(session.get("track") or ""), str(session.get("track_config") or "")
    if limit:
        from app import pitentry
        entry = pitentry.read(track, config)   # (it checks the names: from the server's own session, still never a path)
    with _lock:
        if gen == rc.pit_limit_gen:   # (not when the director saved a new limit while this was reading)
            rc.pit_limit = limit
            rc.pit_entry = entry


def refresh_blue(rc, inst) -> None:
    """The shared cars (their mandatory stops count together) and, for a blue flag that counts corners or waits for room, the track's corners (a request thread: it reads
    the database; asked again every minute until the track's shape has been learnt)."""
    rc.shared_cars = inst.acsp.board.shared
    session = rc.session_ref if isinstance(rc.session_ref, dict) else {}
    key = (str(session.get("track") or ""), str(session.get("track_config") or ""))
    rule = (rc.rules or {}).get("blue") or {}
    if not key[0] or not (rule.get("room_m") or rule.get("mode") == "corners") or rc.blue_geo_try[0] == key and (rc.blue_geo or time.monotonic() - rc.blue_geo_try[1] < 60):
        return
    from app.live import trackshape
    rc.blue_geo_try = (key, time.monotonic())
    rc.blue_geo = trackshape.geometry(*key)


def refresh_zones(rc) -> None:
    """The track's zones for the sector flags into the state (a request thread: it reads the track's sections.ini, only when the track changes)."""
    session = rc.session_ref if isinstance(rc.session_ref, dict) else {}
    key = (str(session.get("track") or ""), str(session.get("track_config") or ""))
    if key == rc.zones_key or not key[0]:
        return
    from app.live import trackzones
    rc.set_zones(key, trackzones.zones(*key))


class SectorFlagIn(BaseModel):
    zone: Annotated[int, Field(strict=True, ge=0, le=255)] | None = None   # the zone's index in the state's `zones` (strict: a true/false is no zone)
    kind: Literal["yellow", "double"] | None = None                     # null takes the flag off (zone and kind null: every sector flag off)


@control_router.post("/sector-flag")
def sector_flag(server_id: int, body: SectorFlagIn, sess: SessionDep) -> dict:
    """A local flag on one zone of the track (its sections.ini, or a third of the lap): a notice on the screen of whoever drives into it. Nobody is judged for passing."""
    _, rc = _control(server_id, sess)
    refresh_zones(rc)
    try:
        rc.set_sector_flag(body.zone, body.kind)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return rc.snapshot()


class DamageIn(BaseModel):
    car_id: int = Field(ge=0, le=255)
    name: str = Field(max_length=80)
    level: int = Field(ge=0, le=100)


@state_router.post("/race-control/damage", status_code=204)
def report_damage(server_id: int, body: DamageIn, sess: SessionDep) -> None:
    """The hub of a car says how damaged it is (0-100 %, read by its own game): client evidence for the orange disc (rule `meatball`). 409 when that car is not that driver, like the other hub reports."""
    _get(sess, server_id)
    inst = _live(server_id)
    car = inst.acsp.cars.get(body.car_id) if inst else None
    if not car or (car.get("driver_name") or "").strip().lower() != body.name.strip().lower():
        raise HTTPException(409, "that car is not that driver")
    rc = state_of(server_id, True, inst.acsp.session)
    if rc:
        rc.damage_report(body.car_id, body.level, time.time())


Finite = Annotated[float, Field(allow_inf_nan=False)]


class ShadowIn(BaseModel):
    """What the trainer's game says about itself (shadow mode, app/setupcheck.py `declared`): every field optional, nothing else accepted. Self-declared."""
    model_config = ConfigDict(extra="forbid")
    ai: bool | None = None
    abs: int | None = Field(default=None, ge=0, le=10)
    tc: int | None = Field(default=None, ge=0, le=10)
    fuel: Finite | None = Field(default=None, ge=0, le=1000)
    ballast: Finite | None = Field(default=None, ge=0, le=10000)
    restrictor: Finite | None = Field(default=None, ge=0, le=1000)
    dmg: list[Annotated[float, Field(ge=0, le=1e6, allow_inf_nan=False)]] | None = Field(default=None, max_length=5)


class SetupIn(BaseModel):
    car_id: int = Field(ge=0, le=255)
    guid: str = Field(pattern=r"^7656119\d{10}$")
    spinners: dict[str, int] = Field(max_length=400)
    editable: bool | None = None
    state: str | None = Field(default=None, max_length=20)
    hash: str | None = Field(default=None, max_length=16)
    shadow: ShadowIn | None = None
    apps: dict[str, Literal["ok", "missing", "?"]] | None = Field(default=None, max_length=10)
    v: str | int | None = None

    @field_validator("apps")
    @classmethod
    def _app_names(cls, apps):
        if apps is not None and any(not re.fullmatch(r"(?:lua|python)/[A-Za-z0-9_-]{1,40}", name) for name in apps):
            raise ValueError("invalid app name")
        return apps

    @field_validator("spinners")
    @classmethod
    def _names(cls, v: dict[str, int]) -> dict[str, int]:
        for k, n in v.items():
            if not re.fullmatch(r"[A-Za-z0-9_.\-]{1,40}", k) or abs(n) > 10_000_000:
                raise ValueError(f"bad setup item {k!r}")
        return v


@state_router.post("/race-control/setup-report", status_code=200, dependencies=[Depends(require_any("reporter", "admin"))])   # (only the website reports: a driver's token could name anyone's Steam ID)
def report_setup(server_id: int, body: SetupIn, sess: SessionDep) -> dict:
    """The CSP trainer of a car says what its setup is (`ac.getSetupSpinners()`), forwarded by the website, which found the car from the driver's telemetry token (the Steam ID). Compared against the
    fixed setup of that slot (app/setupcheck.py). 409 when the slot is not that Steam ID's. Answers the verdict's status. Self-declared evidence: nothing is decided here."""
    server = _get(sess, server_id)
    inst = _live(server_id)
    car = inst.acsp.cars.get(body.car_id) if inst else None
    if not car or car.get("driver_guid") != body.guid:
        raise HTTPException(409, "that car is not that driver")
    name = car.get("driver_name") or ""
    fixed_name, fixed, error = setupcheck.fixed_for(server_id, body.car_id)   # (disk, outside any lock)
    editable = body.editable
    if fixed is None and error is None and body.car_id in inst.acsp.board.shared and (inst.acsp.cars.get(body.car_id) or {}).get("driver_guid") == body.guid:   # (endurance: the first driver's is the car's; asked again, the files took a while)
        if fixed := setupcheck.team_reference(server_id, body.car_id, body.guid, body.spinners, endurance.active(server.session).get("setup_free")):
            fixed_name, editable = "relevo: setup del primer piloto", False   # (the menu is open here on purpose)
    verdict = setupcheck.compare(fixed, body.spinners, editable, error)
    shadow = body.shadow.model_dump(exclude_none=True) if body.shadow else {}
    observed = setupcheck.declared(server_id, body.car_id, shadow)   # (disk, outside any lock)
    try:
        pos = car.get("pos")
        in_pits = inst.acsp.in_box(pos, 20) if pos and inst.acsp.pit_anchors else None
        if (inst.acsp.cars.get(body.car_id) or {}).get("driver_guid") == body.guid:   # (the files were read since the first look: the slot may have changed hands)
            observed.extend(inst.acsp.shadow.observe_fuel(body.car_id, body.guid, shadow.get("fuel"), in_pits, shadow.get("dmg")))
    except Exception:
        log.exception("anti-cheat fuel observation")
    occupant = lambda: (inst.acsp.cars.get(body.car_id) or {}).get("driver_guid")
    if not setupcheck.publish(server_id, body.car_id, body.guid, name, fixed_name, verdict, body.editable, body.state, body.hash, body.spinners, occupant, shadow, observed):
        raise HTTPException(409, "that car is not that driver")   # (the slot changed hands while the files were read)
    try:
        from app import anticheat_log
        keys = [d["key"] for d in verdict["diffs"]]
        anticheat_log.log(server_id, "setup", body.guid, {"car": car.get("car_model"), "status": verdict["status"], "diff_count": len(keys), "diff_keys": keys})
    except Exception:
        log.exception("anti-cheat setup log")
    from app.league import server_detectors
    required = server_detectors(server)[0].required_apps
    try:
        anticheat_action.feed_apps(server_id, body.guid, body.car_id, name, required, body.apps, occupant)
        anticheat_action.feed(server_id, body.guid, body.car_id, name, verdict, observed, anticheat_action.mode(sess, server_id), body.v, occupant)
    except Exception:
        log.exception("anti-cheat report failed for server %s", server_id)
    if verdict["status"] in ("diff", "editable"):   # the black box: the trace of the car when its report said so (once per kind and driver)
        inst.acsp.shadow.capture(body.car_id, body.guid, "setup_" + verdict["status"], "report")
    if any(o["level"] == "odd" for o in observed):
        inst.acsp.shadow.capture(body.car_id, body.guid, "declared", "report")
    return {"status": verdict["status"], **({"required_apps": required.apps} if required else {})}


class AnticheatActionIn(BaseModel):
    action: Literal["off", "warn", "kick"]


@control_router.get("/anticheat-action", dependencies=[Depends(require("admin"))])
def get_anticheat_action(server_id: int, sess: SessionDep) -> dict:
    _get(sess, server_id)
    return {"action": anticheat_action.mode(sess, server_id)}


@control_router.put("/anticheat-action", dependencies=[Depends(require("admin"))])
def set_anticheat_action(server_id: int, body: AnticheatActionIn, sess: SessionDep) -> dict:
    _get(sess, server_id)
    row = sess.get(Setting, "anticheat_action")
    values = dict(row.value) if row and isinstance(row.value, dict) else {}
    previous = values.get(str(server_id), "off")
    values[str(server_id)] = body.action
    sess.merge(Setting(key="anticheat_action", value=values))
    sess.commit()
    if previous != body.action:
        anticheat_action.new_session(server_id)
        metrics.enqueue(server_id, "anticheat_action", value=body.action)
    return {"action": body.action}


@control_router.get("/setup-reports")
def setup_reports(server_id: int, sess: SessionDep) -> dict:
    """/admin/setup: every connected car with its last setup report and its verdict against the fixed setup (`no_report` when a car with a fixed setup sent nothing fresh)."""
    _get(sess, server_id)
    inst = _live(server_id)
    if not inst:
        raise HTTPException(409, "server not running or ACSP plugin not connected")
    cars = {i: dict(c) for i, c in list(inst.acsp.cars.items())}   # (a copy: the event loop changes it)
    groups = {}
    for i, c in cars.items():   # (each car is compared with the same model on the same fixed setup; one whose setup cannot be read is compared with nobody)
        name, _values, error = setupcheck.fixed_for(server_id, i)
        groups[i] = {**c, "setup": f"?unknown-{i}" if error else name}
    rows = setupcheck.listing(server_id, cars, inst.acsp.gearing.verdicts(groups), inst.acsp.shadow.verdicts())
    for r in rows:
        r["action"] = anticheat_action.status(server_id, r["car_id"], r["guid"])
    for r in rows:   # the black box of alerts only seen when asked (the trace ends now, not when the gearing went odd: `source` says so)
        if r["contradiction"]:
            inst.acsp.shadow.capture(r["car_id"], r["guid"], "contradiction", "query")
        elif (r.get("gearing") or {}).get("status") == "odd":
            inst.acsp.shadow.capture(r["car_id"], r["guid"], "gearing", "query")
    return {"cars": rows, "live_s": setupcheck.LIVE_S}


@control_router.get("/blackbox/{car_id}")
def blackbox(server_id: int, car_id: int, guid: Annotated[str, Query(pattern=r"^7656119\d{10}$")], sess: SessionDep) -> dict:
    """The frozen traces of a driver (app/live/shadow.py): [{kind, source, at, samples [[wall time, spline, speed m/s, raw gear, rpm, x, z]]}]. Empty when the slot is someone else's now."""
    _get(sess, server_id)
    inst = _live(server_id)
    if not inst:
        raise HTTPException(409, "server not running or ACSP plugin not connected")
    return {"captures": inst.acsp.shadow.captures(car_id, guid)}


def _control(server_id: int, sess: SessionDep):
    server = _get(sess, server_id)
    inst = _live(server_id)
    if not inst:
        raise HTTPException(409, "server not running or ACSP plugin not connected")
    rc = state_of(server_id, True, inst.acsp.session, create=True)
    rc.audit_guids = {i: c.get("driver_guid") for i, c in inst.acsp.cars.items()}
    rc.audit_revision = (server.session or {}).get("rulebook_revision")
    return inst, rc


def leader_laps_abs(board, pace_car) -> int:
    return max((d.laps for d in board.drivers if d.connected and d.car_id != pace_car), default=0)   # (acServer's own lap count; a car that left keeps its laps on the board but is not the leader on track)


def last_lap_bytes(session: dict, leader_laps: int, elapsed_ms: int, restore: dict | None = None) -> tuple[bytes, dict] | None:
    """The director's white flag is the last lap, in a laps race or a timed one: acServer is told (SET_SESSION_INFO) to end the race after the lap the leader is on. A laps race: the distance becomes
    the leader's laps + 1; a timed one: the time is cut to what has elapsed (the leader's next crossing is then the chequered). Returns (packet, what to put back); `restore` = the originals: the packet
    that gives them back (yellow or green after the white flag). None when the session is not a race or has nothing to cut."""
    if session.get("session_type") != RACE_TYPE or session.get("session_index") is None:
        return None
    laps, minutes = int(session.get("laps") or 0), int(session.get("time_min") or 0)
    if restore is not None:
        laps, minutes = restore["laps"], restore["time_min"]
    elif laps:
        if leader_laps <= 0:
            log.error("white flag: invalid leader lap count %s", leader_laps)
            return None
        if leader_laps + 1 >= laps:
            return None   # (already the last lap)
        laps = leader_laps + 1
    elif minutes:
        minutes = max(1, elapsed_ms // 60000)
    else:
        return None
    pkt = acsp.encode_set_session_info(session["session_index"], session.get("name", ""), RACE_TYPE, laps, minutes, int(session.get("wait_time") or 0))
    return pkt, {"laps": int(session.get("laps") or 0), "time_min": int(session.get("time_min") or 0)}


def apply_last_lap(inst, rc, flag: str) -> None:
    """A director's flag: white = this is the last lap (any race); yellow/green/VSC/FCY after it = the race goes on, the original distance or time is given back. NASCAR moves its own distance."""
    ses = inst.acsp.session or {}
    if ses.get("session_type") != RACE_TYPE:
        return
    if rc.nascar:
        if flag == "white" and rc.last_lap_orig is None and rc.nascar.phase == "racing" and rc.nascar.laps + 1 < rc.nascar.total:
            total = rc.nascar.total
            try:
                rc.nascar.set_total(max(2, rc.nascar.laps + 1))
                rc.last_lap_orig = {"total": total}   # (only if the distance moved: explicit stage ends refuse it and the engine keeps its own white flag)
            except ValueError:
                log.info("white flag: this NASCAR race has explicit stage ends, its distance stays")
        elif flag != "white" and rc.last_lap_orig and flag != "checkered":
            total, rc.last_lap_orig = rc.last_lap_orig["total"], None
            rc.nascar.set_total(total)
        return
    leader = leader_laps_abs(inst.acsp.board, rc.pace_car)
    if flag == "white" and rc.last_lap_orig is None:
        elapsed_ms = inst.acsp.board.elapsed_ms()
        out = last_lap_bytes(ses, leader, elapsed_ms)
        if out:
            rc.last_lap_orig = out[1]
            inst.acsp.send(out[0])
            laps = out[1]["laps"]
            rc.audit("last_lap_cut", laps_before=laps, laps_after=leader + 1 if laps else 0,
                     minutes=out[1]["time_min"] if laps else max(1, elapsed_ms // 60000), leader_laps=leader, executed=True)
    elif flag in ("yellow", "green", "vsc", "fcy") and rc.last_lap_orig:
        out = last_lap_bytes(ses, leader, 0, restore=rc.last_lap_orig)
        rc.last_lap_orig = None
        if out:
            inst.acsp.send(out[0])


@control_router.post("")
def set_flag(server_id: int, body: FlagIn, sess: SessionDep) -> dict:
    from app import league
    inst, rc = _control(server_id, sess)
    cfg = league.effective_rules(server_id)["vsc"]   # what the director did not say is the server's rule (Reglas del servidor)
    pace = body.pace_kmh if body.pace_kmh is not None else cfg["fcy_kmh" if body.flag == "fcy" else "vsc_kmh"] if body.flag in ("vsc", "fcy") else None
    grace = body.grace_s if body.grace_s is not None else cfg["grace_s"]
    tol = body.tolerance_kmh if body.tolerance_kmh is not None else cfg["tolerance_kmh"]
    penalty = body.penalty or PenaltyCfg(kind=cfg["penalty"], laps=cfg["laps"], warnings=cfg["warnings"], severe_s=cfg["severe_s"])
    try:
        actions = rc.set_flag(body.flag, pace, grace, tol, penalty.model_dump(), field=inst.acsp.field)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    if body.flag == "vsc":   # a VSC is time per sector and NEVER says a speed (the owner's rule)
        pen = f" · si baja del límite: drive-through de {penalty.laps} vueltas" if penalty.kind == "pits" else ""
        _say(rc, f"VIRTUAL SAFETY CAR: reduce el ritmo en {grace} s · mantén el delta positivo{pen}", "flag")
    elif body.flag in ("vsc", "fcy"):
        pen = f" · si sigues por encima: drive-through de {penalty.laps} vueltas" if penalty.kind == "pits" else ""
        name = "VIRTUAL SAFETY CAR" if body.flag == "vsc" else "FULL COURSE YELLOW"
        _say(rc, f"{name}: baja a {pace} km/h en {grace} s{pen}", "flag")
    else:
        _say(rc, SAY[body.flag], "flag")
    if body.flag == "checkered":
        laps = max(0, rc.leader_laps_seen - (rc.lap_base if rc.nascar else 0))
        if laps > 0:
            _mark_finish(server_id, laps, inst)
    with _lock:
        apply_last_lap(inst, rc, body.flag)
    nascar_actions(server_id, rc, actions)   # (after the director's own notice: a white flag the engine adds comes last)
    return rc.snapshot()


class FlagNoticeIn(BaseModel):
    kind: Literal["blue", "bw-warning", "meatball", "black", "yellow-double", "red", "track-limits"]
    car_id: int | None = Field(default=None, ge=0, le=255)   # None = every driver (yellow-double and red only)
    on: bool = True   # red only: False withdraws it (the red flag lives next to the track flag, no flag withdraws it)


@control_router.post("/flag-notice")
def flag_notice(server_id: int, body: FlagNoticeIn, sess: SessionDep) -> dict:
    """A flag shown by hand: blue, black-and-white, black, orange disc and track limits go to ONE driver; the double yellow and the red to everybody. Only a notice, except the BLACK flag: nothing gives it
    by itself, the director's one is real (laps to come into the pits, then disqualification: out of the server for the rest of the race). It does not make the game's own black flag; the red does not stop the session."""
    if body.kind in PER_DRIVER and body.car_id is None:
        raise HTTPException(422, "esta bandera es para un piloto: indica car_id")
    _, rc = _control(server_id, sess)
    if body.kind == "red":
        inst = _live(server_id)
        rc.set_red(body.on, field=inst.acsp.field if inst else None)   # (the cars have `pit_s` seconds to be in the pit lane; it stays beside any track flag until withdrawn)
        if not body.on:
            rc.drop_hold("red-order")
            if inst and rc.red_ref and rc._is_race() and rc.flag not in CAUTION and (rc.nascar or rc.pace_car is not None):   # a race with a pace car: the field goes out, laps the track and forms up on the grid in the frozen order
                actions = rc.set_flag("yellow", field=inst.acsp.field)   # (the caution holds the red's reference order: nobody passes, the line-up notices say each place)
                _say(rc, "BANDERA ROJA RETIRADA: salid a pista, una vuelta y formad la parrilla en el orden congelado", "flag")
                nascar_actions(server_id, rc, actions)
            return rc.snapshot()
        if rc.red_ref and inst:
            top = " · ".join(f"{i + 1} {_name(inst, c)}" for i, c in enumerate(rc.red_ref["order"][:10]))
            _say(rc, f"ORDEN DE REINICIO (vuelta {rc.red_ref['lap']}): {top}", "race", hold="red-order")
    if body.kind == "black" and rc.show_black(body.car_id):   # (the black flag of the director is a real one: laps to come into the pits or disqualification; nothing else shows it)
        log.info("black flag shown by the director to car %s", body.car_id)
    _say(rc, FLAG_NOTICES[body.kind], "flag", -1 if body.car_id is None else body.car_id)
    log.info("flag-notice %s to %s", body.kind, body.car_id)
    return rc.snapshot()


class NascarIn(BaseModel):
    total: int = Field(ge=0, le=MAX_TOTAL)
    stages: list[int] | None = Field(default=None, min_length=1)
    shares: list[Annotated[float, Field(gt=0, le=MAX_SHARE, allow_inf_nan=False)]] | None = Field(default=None, min_length=1, max_length=MAX_SHARES)
    next_delay_min: int | None = Field(default=None, ge=0, le=60)


def armed_view(inst, server) -> dict | None:
    """The NASCAR arming of a SERVER (not of a session): what the director armed, kept for the races until the session is stopped. {total, shares} or None. The engine itself only exists in a race;
    this is what survives practice, qualifying and restarts (the memory of the running instance, which is the saved session of the server as of the last apply or arming)."""
    cfg = getattr(inst, "nascar_config", None) if inst is not None else (server.session or {}).get("nascar")
    return {"total": cfg["total"], "shares": list(cfg["shares"]) if cfg.get("shares") is not None else None} if cfg else None   # (a preset may leave the shares to the default)


_arm_lock = threading.Lock()   # one arming at a time: the database and the instance's memory must end with the same one when two directors press at once


def _remember_nascar(sess: Session, server_id: int, inst, remembered: dict | None) -> None:
    """Keep the arming for the next race and for every later one until the session is stopped (the in-memory engine is reset by every new_session; the instance arms a fresh one from this)."""
    with _arm_lock:
        server = _get(sess, server_id)
        saved = dict(server.session or {})   # a new dict: a JSON column does not notice in-place changes
        saved.pop("nascar", None)
        if remembered:
            saved["nascar"] = remembered
        server.session = saved or None
        sess.add(server)
        try:
            sess.commit()
        except SQLAlchemyError as e:   # the live engine did change (that is what was asked): say only the memory for later races failed
            sess.rollback()
            log.warning("NASCAR could not be saved for server %s: %s", server_id, e)
            raise HTTPException(503, "NASCAR quedó armado en esta carrera, pero no se pudo guardar para las siguientes") from e
        inst.nascar_config = remembered


@control_router.post("/nascar")
@control_router.patch("/nascar")
def configure_nascar(server_id: int, body: NascarIn, sess: SessionDep) -> dict:
    """Arm (or, with total 0, disarm) NASCAR on the server. In a RACE the engine starts now (and is remembered for the races that follow); in practice or qualifying nothing runs: it is armed for the
    next race only, and the arming stays on the server through practice, qualifying and restarts until the session is stopped (`armed_view`, race-state `nascar_armed`)."""
    inst, rc = _control(server_id, sess)
    shares = tuple(body.shares) if body.shares is not None else None
    if (inst.acsp.session or {}).get("session_type") != RACE_TYPE:
        if body.stages is not None:
            raise HTTPException(422, "las etapas explícitas solo se pueden armar dentro de una carrera")
        was = armed_view(inst, None)
        if shares is None and was and was["shares"] is not None:   # as with a live engine: a change of distance alone keeps the shares that were armed
            shares = tuple(was["shares"])
        try:
            trial = RaceControl(None)   # a throwaway engine: the same checks as a live one, nothing runs
            trial.configure_nascar(body.total, None, shares, body.next_delay_min)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        remembered = {"total": trial.nascar.total, "shares": list(trial.nascar.shares)} if trial.nascar else None
        _remember_nascar(sess, server_id, inst, remembered)
        if (inst.acsp.session or {}).get("session_type") == RACE_TYPE:   # a race began while this was being saved: its engine was armed from the OLD memory, so arm it now
            return configure_nascar(server_id, body, sess)
        return {**rc.snapshot(), "nascar_armed": armed_view(inst, None), "pit_hold": _pit_hold(server_id, inst), "grid_box": _grid_box(server_id, inst), "pit_start": _pit_start(server_id, inst)}   # (the wait after the finish, next_delay_min, is a live engine's: it is set when the race has started)
    try:
        actions = rc.configure_nascar(body.total, body.stages, shares, body.next_delay_min)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    nascar_actions(server_id, rc, actions)
    # Remember it for the next race (the in-memory engine is reset by every new_session). Explicit `stages` are API-only and not part of a preset.
    if not rc.nascar:
        remembered = None
    elif not rc.nascar.fixed_ends:
        remembered = {"total": rc.nascar.total, "shares": list(rc.nascar.shares)}
    else:
        return {**rc.snapshot(), "nascar_armed": armed_view(inst, None), "pit_hold": _pit_hold(server_id, inst), "grid_box": _grid_box(server_id, inst), "pit_start": _pit_start(server_id, inst)}
    _remember_nascar(sess, server_id, inst, remembered)
    return {**rc.snapshot(), "nascar_armed": armed_view(inst, None), "pit_hold": _pit_hold(server_id, inst), "grid_box": _grid_box(server_id, inst), "pit_start": _pit_start(server_id, inst)}


def disarm_when_stopped(server_id: int, was) -> None:
    """The session was stopped (the director's stop, the end of an event, the idle stop): the arming goes with it, but only the arming that INSTANCE had (`was`): if a newer apply has saved another one
    meanwhile it is the next session's and stays. A restart for an apply is NOT this (it writes the new session first)."""
    if not was:
        return
    with _arm_lock, Session(engine) as sess:
        server = sess.get(Server, server_id)
        if server is not None and (server.session or {}).get("nascar") == was:
            saved = dict(server.session)
            saved.pop("nascar", None)
            server.session = saved or None
            sess.add(server)
            sess.commit()


supervisor.stopped_hooks.append(disarm_when_stopped)


PITS_OPEN = "BOXES ABIERTOS: aprovecha para parar"


def nascar_actions(server_id: int, rc, actions: list[tuple], crossing: int | None = None) -> None:
    inst = _live(server_id)
    if not inst:
        return
    nonracing = _non_racing_guids(time.time())   # (read outside the lock: it may query the database)
    queue = sorted(actions, key=lambda a: a[0] == "say")   # flags and the finish first, the messages after: the notice never shows before the flag it announces
    while queue:
        action = queue.pop(0)
        with _lock:
            if state_of(server_id, True, inst.acsp.session) is not rc or not rc.nascar:
                return
            if action[0] == "flag" and rc.nascar.flag == action[1]:
                queue += rc.set_flag(action[1], source="nascar", field=inst.acsp.field)   # (a stage-break yellow starts a caution: its free pass and order notices come back)
            elif action[0] == "finish" and rc.nascar.phase == DRAINING and rc.finish_wait is None:
                rc.finish_wait = {i for i, c in inst.acsp.cars.items() if i != crossing and i != rc.pace_car and c.get("driver_guid") not in nonracing}   # (spectators and the safety car do not hold the result)
                rc.finish_deadline = time.time() + 90
                rc._bump()
        if action[0] == "say":
            _say(rc, action[1], "race")
        elif action[0] == "finish" and crossing is not None:   # the checkered came with the lap of the first car to complete the distance: that car is the winner (AC ranks by laps, then by time)
            log.info("winner: car %s (%s)", crossing, _name(inst, crossing))
            _mark_finish(server_id, rc.leader_laps_seen, inst)
            rc.notify(f"GANADOR: {_name(inst, crossing)}", "winner", hold="winner")   # (stays until the session restarts: state_of forgets it with the session)
        elif action[0] == "caution":
            _say(rc, "AMARILLA: orden congelado, nadie adelanta", "flag")
            eta = rc.caution_eta() or {}
            closed = "BOXES CERRADOS: solo con permiso del director" + (f" · abren en la vuelta {eta['pits']}" if eta.get("pits") else "")   # (the lap goes last: the hub writes it over the banner)
            _say(rc, PITS_OPEN if rc.caution and rc.caution.pits_open else closed, "flag", hold="pits")   # (a stage break's "break" action may have come first)
            if action[1] is not None:
                _say(rc, f"FREE PASS: {_name(inst, action[1])}", "race", hold="freepass")
                _say(rc, "FREE PASS: pasa al pace car por fuera y ponte al final de la fila", "race", action[1], hold="freepass-car")
            else:
                _say(rc, "SIN FREE PASS", "race", hold="freepass")
        elif action[0] == "spun":
            _say(rc, "TROMPO: te formas al final de la fila", "race", action[1])
        elif action[0] == "break":
            lap = rc.stage_break(crossing is not None)
            _record_stage(server_id, inst, rc)
            if lap is not None:
                _say(rc, PITS_OPEN, "flag", hold="pits")
                if lap:
                    _say(rc, f"REINICIO: bandera verde en la vuelta {lap}", "race", hold="restart-lap")
        elif action[0] == "no_free_pass":
            rc.drop_hold("freepass-car")
            _say(rc, f"FREE PASS anulado: {_name(inst, action[1])} entró a boxes", "race", hold="freepass")
        elif action[0] == "pit_violation":
            _say(rc, "DRIVE-THROUGH: boxes cerrados bajo amarilla", "penalty", action[1])
        elif action[0] == "violation":
            _say(rc, "DRIVE-THROUGH: adelantaste bajo amarilla", "penalty", action[1])


_stage_files = threading.Lock()   # the journal of the stages is written by the race thread and filed by the ACSP loop: one at a time


def _results_dir(server_id: int) -> Path:
    return Path(settings.data_dir) / "instances" / str(server_id) / "results"


def _record_stage(server_id: int, inst, rc) -> None:
    """A stage of a NASCAR race ended: the order of the field at that moment goes to disk at once (results/stages.pending), because the points of the stage are read from it when the race is counted.
    Cars that do not race (director, caster, pace car) and cars that are gone take no place."""
    with _lock:
        stage = rc.nascar.stage + 1 if rc.nascar else 0
        if not (rc.caution and rc.nascar) or stage in rc.stage_log:   # (a repeated break does not rewrite a stage that is over)
            return
        out, order = _non_racing_guids(time.time()), []
        for car in rc.caution.frozen:
            g = "" if car in rc.caution.gone else (inst.acsp.cars.get(car) or {}).get("driver_guid") or ""   # (a car that left: its slot may be somebody else's now)
            if g and g not in out and g not in order:
                order.append(g)
        first = not rc.stage_log
        rc.stage_log[stage] = order[:40]
        data = {"at": time.time(), "stages": [{"stage": n, "order": o} for n, o in sorted(rc.stage_log.items())]}
    d = _results_dir(server_id)
    try:
        d.mkdir(parents=True, exist_ok=True)
        with _stage_files:
            if first:
                claim_orphan(d)   # (the journal of the race before, if its session end was never heard of, is not lost)
            tmp = d / (STAGES_PENDING + ".tmp")
            tmp.write_text(json.dumps(data))
            os.replace(tmp, d / STAGES_PENDING)
    except OSError:
        log.exception("could not write the stage order of server %s", server_id)
        with _lock:
            rc.stage_log.pop(stage, None)   # (not saved: the next look at this stage tries again)


def claim_pace(server_id: int, filename: str) -> None:
    """The session ended and acServer wrote `filename`: who was the pace car in it is kept beside the result, so those laps never count for them (results.non_racing_for).
    ponytail: only this process's memory; a manager restart mid-session or a lost end-of-session message leaves the roster's «no compite» as the only mark."""
    name = re.split(r"[\\/]", str(filename))[-1]
    from app.gridtimes import pace_guid
    seen = _pace_seen.pop(server_id, set()) | ({pace_guid(server_id)} - {""})   # (and whoever is it right now: named after the last periodic look)
    if seen and name.endswith(".json"):
        try:
            (_results_dir(server_id) / (name[: -len(".json")] + PACE_SUFFIX)).write_text(json.dumps(sorted(seen)))
        except OSError:
            log.exception("could not write who drove the pace car in %s", name)


def claim_contacts(server_id: int, filename: str, drivers) -> None:
    """The session ended and acServer wrote `filename`: how many times each driver touched another car / the wall goes beside the result (a count for the results page; it is no sanction)."""
    name = re.split(r"[\\/]", str(filename))[-1]
    counts: dict[str, list[int]] = {}
    for d in drivers:   # (by who sat in the car when it happened; the totals of a plain car are the same thing)
        for g, (car, wall) in d.hits_by.items():
            mine = counts.setdefault(str(g), [0, 0])
            mine[0] += car
            mine[1] += wall
    if counts and name.endswith(".json"):
        try:
            dst = _results_dir(server_id) / (name[: -len(".json")] + CONTACTS_SUFFIX)
            tmp = dst.with_name(dst.name + ".tmp")   # (a request reading the result must never see half a file)
            tmp.write_text(json.dumps(counts))
            os.replace(tmp, dst)
        except OSError:
            log.exception("could not write the contacts of %s", name)


def claim_stages(server_id: int, filename: str) -> None:
    """acServer said the session ended and wrote `filename`: if it is a race and a NASCAR journal is waiting, it becomes that result's own (<result>.stages)."""
    name = re.split(r"[\\/]", str(filename))[-1]
    d = _results_dir(server_id)
    if not name.endswith("_RACE.json"):
        return
    with _stage_files:
        if pending_is_unclaimed(d, name):   # (a journal older than another race result is a lost one: not this race's)
            try:
                os.replace(d / STAGES_PENDING, d / (name[: -len(".json")] + STAGES_SUFFIX))
            except OSError:
                log.exception("could not file the stage order of %s", name)


def _mark_finish(server_id: int, laps: int, inst) -> None:
    """The chequered flag fell: acServer goes on counting the laps of a race it does not know is over, so the result file is cut at this moment (app/results.py `_finish_cut`). `guids` = who is connected now: whoever joins after the flag is not in the race."""
    d = _results_dir(server_id)
    try:
        d.mkdir(parents=True, exist_ok=True)
        now = time.time()
        (d / f"{int(now)}{FINISH_SUFFIX}").write_text(json.dumps({"at": now, "laps": laps, "guids": sorted(str(g) for c in inst.acsp.cars.values() if (g := c.get("driver_guid")))}))
    except OSError:
        log.exception("could not write the finish marker of server %s", server_id)


def race_leader(event: dict, pace: int | None = None) -> int:
    """The car with the most laps in a lap event's leaderboard (the safety car does not race). A tie goes to the first row of those tied (acServer lists the cars in race order: the one that reached that lap first; the car that just crossed is the last to get there)."""
    rows = [r for r in event["leaderboard"] if r["car_id"] != pace]
    if not rows:
        return event["car_id"]
    top = max(r["laps"] for r in rows)
    tied = [r["car_id"] for r in rows if r["laps"] == top]
    return tied[0]


LEADER_GRACE_S = 120   # s after the first completed car without the leader completing (he retired on his last lap): the best placed completed car is the winner. The wait is the longer of this and 3 of his laps


def _flag_out(rc, flag: str, over: tuple = ()) -> bool:
    """The flag the director's button would show, from the state: the hub draws white and chequered from `rc.flag` and DROPS notices with their text (hl_hub.lua NOTICE_SKIP). Only from green or
    white, checked and set under the same lock (the director's VSC may arrive from another thread): a VSC, an FCY or a yellow in force is not taken off by a flag that only says the race is ending.
    True = shown. Like the director's own chequered flag, it ends what only runs under green or white (the automatic blue / danger flags, DRS) for the cars still on their last lap."""
    with _lock:
        if rc.flag == flag or rc.flag not in ("green", "white", *over):   # (`over`: the cautions this flag of the finish IS shown over: the end of a race does not wait for them)
            return False
        rc.set_flag(flag, source="finish")
    _say(rc, SAY[flag], "flag")
    return True


def _declare_winner(client, rc, win: int, crossing: int) -> None:
    client.winner_done = True
    name = client.cars.get(win, {}).get("driver_name") or f"#{win}"
    log.info("winner: car %s (%s) completed the race, crossing car %s", win, name, crossing)
    client.finish_flag_pending = not _flag_out(rc, "checkered", over=("yellow", "vsc", "fcy"))   # (a race finishes under a yellow / VSC / FCY too, no overtime: the leader's crossing shows the chequered over it)
    rc.notify(f"GANADOR: {name}", "winner", hold="winner")


def plain_winner(client, event: dict) -> None:
    """A race without NASCAR: the chequered flag and the winner come when acServer says the LEADER completed the race (`has_completed` of his row of the leaderboard), never when the time
    runs out or when the first car crosses after it. In a timed race the time ends and every car drives the lap it is on: the leader's crossing is the finish, and a car that crosses before him
    (a lapped one, or one behind) goes on until the next crossing (real race, 15 Nov: Joseph crossed at 1811 s and raced to 1932 s; the leader finished at 1851 s). In a race by laps it is the
    same moment. The leader = most laps, a tie to the first row (acServer lists them in race order). The white flag of a race by laps is the leader's last lap; of a timed one, `plain_white_tick`.
    If the leader never completes (he retired on his last lap) `plain_finish_tick` names the best placed car acServer marked completed once the wait has passed."""
    s = client.session
    if s.get("session_type") != 3 or client.winner_done:
        return
    rc = state_of(client.server_id, True, s, create=True)
    if event["car_id"] == rc.pace_car:
        return   # (the safety car crossing the line ends nothing)
    win = race_leader(event, rc.pace_car)
    row = next((r for r in event["leaderboard"] if r["car_id"] == win), None)
    if row is None:
        return
    if row.get("has_completed"):
        _declare_winner(client, rc, win, event["car_id"])
        return
    goal = s.get("laps") or 0
    if goal and row["laps"] == goal - 1 and not getattr(client, "last_lap_shown", False):   # the leader starts the last lap of a race by laps
        client.last_lap_shown = True
        _flag_out(rc, "white", over=("yellow",))   # (the last lap under a yellow: the white comes over it and the race ends with that lap. A VSC / FCY is not taken off: it holds the speed of the cars to the flag)
    client.done_ids = [r["car_id"] for r in event["leaderboard"] if r.get("has_completed") and r["car_id"] != rc.pace_car]   # (acServer's order: laps, then time)
    if client.done_ids and not getattr(client, "first_done_at", 0.0):   # somebody finished but the leader has not: the wait for him starts
        best = next((d.best_ms for d in client.board.drivers if d.car_id == win), 0) if hasattr(client, "board") else 0
        client.first_done_at, client.finish_grace_s = time.time(), max(LEADER_GRACE_S, 3 * best / 1000)


def plain_finish_tick(now: float) -> None:
    """Two things `plain_winner` cannot do by itself because no lap event may come: name the winner when the leader never completed (the wait is over), and show the chequered flag that waited
    for a caution to end."""
    for inst in supervisor.live():
        client = inst.acsp
        if client is None or (client.session or {}).get("session_type") != 3:
            continue
        rc = state_of(client.server_id, True, client.session)
        if rc is None or rc.nascar:
            continue
        if client.winner_done and client.finish_flag_pending and _flag_out(rc, "checkered"):
            client.finish_flag_pending = False
        elif not client.winner_done and client.first_done_at and client.done_ids and now - client.first_done_at >= client.finish_grace_s:
            _declare_winner(client, rc, client.done_ids[0], client.done_ids[0])


WHITE_ASK_FROM_S = 3   # s before the end by the MANAGER's clock from which acServer is asked for ITS clock, once a second
WHITE_ANSWER_MAX_S = 3   # s an answer of acServer stays valid for the white flag


def plain_white_tick(now: float) -> None:
    """The white flag of a timed race without NASCAR, shown only when acServer ITSELF has said the time is over: the manager's clock (`session_t0`) only says when to start asking (once a second);
    the flag needs an answer (SESSION_INFO) of the last few seconds whose own `elapsed_ms` is at or past the limit: nothing is extrapolated, so it is never early. It comes at most a second late."""
    for inst in supervisor.live():
        client = inst.acsp
        if client is None:
            continue
        s = client.session or {}
        limit = (s.get("time_min") or 0) * 60
        if s.get("session_type") != 3 or not limit or s.get("laps") or client.winner_done or client.last_lap_shown or now - client.session_t0 < limit - WHITE_ASK_FROM_S:
            continue
        rc = state_of(client.server_id, True, s)
        if rc is None or rc.nascar:
            continue
        if now - client.info_ask >= 1.0:
            client.info_ask = now
            client.send(acsp.encode_get_session_info(-1))
        if now - client.info_at <= WHITE_ANSWER_MAX_S and client.info_elapsed_ms >= limit * 1000:
            client.last_lap_shown = True   # (also when a caution is out and the flag is not shown: asking stops either way)
            _flag_out(rc, "white")


def auto_green(server_id: int, rc, car: int) -> None:
    """The restart leader crossed the line after "to go": the green flag, as the director would send it."""
    inst = _live(server_id)
    if inst and rc.formation:   # a rolling start: the green when the pace car is in the pits and a competitor crosses the line (alone: when it arrives)
        if rc.formation_green(car, set(inst.acsp.cars) <= {rc.pace_car}):
            _say(rc, SAY["green"], "flag")
        elif rc.take_blocked_warning():
            _say(rc, "El pace car no ha entrado a boxes: la bandera verde es manual", "flag")
        return
    with _lock:
        if inst and rc.flag in ("vsc", "fcy"):
            speeds = {c: v for c, info in inst.acsp.cars.items() if (v := speed_kmh(info)) is not None}
            rc.neutralization_clear_tick(inst.acsp.field.samples(), speeds, time.monotonic(), time.time(), connected=set(inst.acsp.cars))
        actions = rc.green_if_due(car, field=inst.acsp.field) if inst else None
    if actions is None:
        if rc.take_blocked_warning():
            _say(rc, "El pace car no ha entrado a boxes: la bandera verde es manual", "flag")
        return
    _say(rc, SAY["green"], "flag")
    nascar_actions(server_id, rc, actions)


def finish_nascar(now: float) -> None:
    """Capture the configured delay at done; later delay edits never move an existing `next_at`."""
    for inst in supervisor.live():
        rc = state_of(inst.server_id, True, inst.acsp.session)
        with _lock:
            if not rc or not rc.nascar:
                continue
            if rc.finish_wait is not None:
                if rc.finish_wait & inst.acsp.cars.keys() and now < rc.finish_deadline:
                    continue
                rc.finish_wait = None
                rc.nascar.done()
                rc.next_at = now + (0 if _STOP_AFTER.get(inst.server_id, (0, None))[1] is inst else rc.next_delay_s)
                rc._bump()
            if rc.next_at is None or now < rc.next_at:
                continue
            rc.next_at = None
            rc._bump()
        sessionswitch.fire(inst.server_id, "next")   # (one change at a time, and the blocked ones are lifted: app/sessionswitch.py)


_STOP_AFTER: dict[int, tuple[float, object]] = {}   # server id -> (deadline, the instance it was asked for; another instance never inherits it): a stop was asked after the chequered flag, the server stops when the result is saved. Not in RaceControl: NEXT_SESSION replaces that state just as acServer writes the file.


def stop_after_save(server_id: int, wait_s: float = 240) -> bool:
    """A stop asked between the chequered flag and the saved result: the field finishes, NEXT_SESSION goes out at once, and `stop_saved_races` stops the server when acServer has written the file.
    False = no race is closing here (stop right away)."""
    inst = supervisor.get(server_id)
    if not inst or not inst.acsp:
        return False
    rc = state_of(server_id, True, inst.acsp.session)
    now = time.time()
    closing = unsaved_race_finish(_results_dir(server_id), now)   # (disk: outside the lock)
    with _lock:
        if not rc or not rc.nascar or not closing:
            return False
        _STOP_AFTER.setdefault(server_id, (now + wait_s, inst))   # (asking again does not push the deadline back)
        if rc.next_at is not None:
            rc.next_at = now
        rc._bump()
    return True


async def stop_saved_races(now: float) -> None:
    live = {i.server_id: i for i in supervisor.live()}
    with _lock:
        for sid in [k for k, (_, ins) in _STOP_AFTER.items() if live.get(k) is not ins]:
            del _STOP_AFTER[sid]   # the server stopped (or was replaced) some other way: nothing left to wait for
        pending = dict(_STOP_AFTER)
    for sid, (at, inst) in pending.items():
        if now < at and unsaved_race_finish(_results_dir(sid), now, max_age=1e9):
            continue   # the field is still crossing, or NEXT_SESSION has not made acServer write the file yet
        with _lock:
            if _STOP_AFTER.pop(sid, None) is None:
                continue
        log.info("server %s: race result saved, stopping as asked", sid)
        await server_service.stop_instance(sid, inst, "manual")   # (no-op if an apply replaced the instance meanwhile)


class AutoYellowIn(BaseModel):
    enabled: bool


@control_router.post("/auto-yellow")
def auto_yellow(server_id: int, body: AutoYellowIn, sess: SessionDep) -> dict:
    """The yellow comes out by itself on a pile-up or a stopped car (off: the director only gets the proposal). Memory only, like the rest of the state."""
    _, rc = _control(server_id, sess)
    with _lock:
        rc.auto_yellow = body.enabled
        rc._bump()
    return rc.snapshot()


@control_router.post("/auto-pace")
def auto_pace(server_id: int, body: AutoYellowIn, sess: SessionDep) -> dict:
    """Every yellow brings the pace car out by itself (off, the default: only the director's «Desplegar pace car» does). Memory only, kept across sessions like the automatic yellow."""
    _, rc = _control(server_id, sess)
    with _lock:
        rc.auto_pace = body.enabled
        rc.audit("auto_pace", enabled=body.enabled, executed=True)
        rc._bump()
    return rc.snapshot()


class PaceCarIn(BaseModel):
    steam_id: str | None = Field(default=None, pattern=r"^[0-9]{17}$")   # the pace car's driver; null: no pace car
    car_id: int | None = Field(default=None, ge=0, le=255)               # older panels: the car now in that slot, turned into its driver's SteamID; null: no pace car
    kmh: int = Field(default=120, ge=PACE_MIN, le=PACE_MAX)


@control_router.post("/give-back/{ob_id}/forgive", status_code=204)
def give_back_forgive(server_id: int, ob_id: int, sess: SessionDep) -> None:
    """The director forgives a place that was owed (the obligation closes, nothing is written)."""
    _, rc = _control(server_id, sess)
    if not rc.give_back_forgive(ob_id):
        raise HTTPException(404, "that obligation is not open")


@control_router.post("/give-back/{ob_id}/sanction", status_code=204)
def give_back_sanction(server_id: int, ob_id: int, sess: SessionDep, user: CurrentUser) -> None:
    """The director sanctions a place that was owed right now, without waiting for the time: the same penalty, written at once. The obligation is only closed once the penalty can be written: with no
    Steam ID (409) or a database that fails (503) it stays open."""
    inst, rc = _control(server_id, sess)
    ob = rc.give_back_peek(ob_id)
    if not ob or not rc.gb_rule:
        raise HTTPException(404, "that obligation is not open")
    seconds = rc.gb_rule["seconds"]
    row = _due_row(inst, ob["car"], ob["creditors"], seconds, time.time(), by=user.username, owner=rc.gb_owner.get(ob_id))
    if not row:
        raise HTTPException(409, "that car has no Steam ID, or its driver changed: no penalty can be written")
    taken = rc.give_back_due_now(ob_id)
    if not taken:
        raise HTTPException(404, "that obligation was closed meanwhile")
    try:
        save_dues([row])
    except Exception as e:   # noqa: BLE001
        rc.give_back_restore(taken)
        log.exception("give-back: sanction of obligation %s could not be written", ob_id)
        raise HTTPException(503, "the penalty could not be written: the obligation is back open") from e
    rc.gb_owner.pop(ob_id, None)
    _due_notices(inst, rc, ob["car"], seconds)


@control_router.post("/pace-car")
def set_pace_car(server_id: int, body: PaceCarIn, sess: SessionDep) -> dict:
    """Which DRIVER is the pace car (by SteamID; his client runs the hub script that drives the car on autopilot) and its pace. It leads under every NASCAR caution and goes in on 'to go'.
    `steam_id` or `car_id` (one of them, `null` removes the pace car); he does not have to be connected yet: his slot is found whenever he joins."""
    inst, rc = _control(server_id, sess)
    given = body.model_fields_set & {"steam_id", "car_id"}
    if len(given) != 1:
        raise HTTPException(422, "send steam_id or car_id (null removes the pace car)")
    steam_id = body.steam_id
    if "car_id" in given and body.car_id is not None:
        car = inst.acsp.cars.get(body.car_id)
        if not car:
            raise HTTPException(409, "that car is not on the server")
        steam_id = car.get("driver_guid") or ""
        if not re.fullmatch(r"[0-9]{17}", steam_id):
            raise HTTPException(409, "that car has no SteamID")
    inst.pace_steam_id = None   # the director chose: what the event named no longer applies
    try:
        if steam_id is None:
            rc.set_pace_car(None)
        else:
            rc.set_pace_car(slot_of(inst.acsp.cars, steam_id), body.kmh, steam_id)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return rc.snapshot()


@control_router.post("/pace-car/pit")
def pace_car_to_pits(server_id: int, sess: SessionDep) -> dict:
    """The director sends the pace car to the pits (it spun, it drives oddly). In a rolling start the green follows when it is in and a competitor crosses; out leading a caution it only goes back (the 'to go' stays the director's)."""
    _, rc = _control(server_id, sess)
    if not rc.pace_to_pits():
        raise HTTPException(409, "no hay pace car en pista")
    return rc.snapshot()


@control_router.post("/pace-car/deploy")
def pace_car_deploy(server_id: int, sess: SessionDep) -> dict:
    """The director deploys the pace car. Under green, or under a VSC / FCY (it ends), the yellow goes out first, as the director's own yellow would."""
    inst, rc = _control(server_id, sess)
    with _lock:   # (one look: a flag of another request cannot slip between the reading and the deployment)
        changed = rc.flag != "yellow"   # (green, or a VSC / FCY that the pace car replaces)
        actions = rc.pace_deploy(field=inst.acsp.field)
    if actions is None:
        raise HTTPException(409, "no hay pace car en el servidor")
    if changed:
        _say(rc, SAY["yellow"], "flag")
        with _lock:
            apply_last_lap(inst, rc, "yellow")
        nascar_actions(server_id, rc, actions)
    return rc.snapshot()


@control_router.post("/pace-car/teleport")
def pace_car_teleport(server_id: int, sess: SessionDep) -> dict:
    """Panic: the pace car is teleported to its box and parks (it drives oddly, it is in the way). The green no longer waits for it."""
    _, rc = _control(server_id, sess)
    if not rc.pace_teleport():
        raise HTTPException(409, "no hay pace car en el servidor")
    return rc.snapshot()


class StartHoldIn(BaseModel):
    step_s: float = Field(ge=0, le=5)   # seconds between the rows of the orderly rolling start; 0 = off


@control_router.put("/start-hold")
def set_start_hold(server_id: int, body: StartHoldIn, sess: SessionDep) -> dict:
    """The orderly start of the rolling start: every driver's hub keeps the car on the brake until its row (two cars of the grid) is called, one row every `step_s`; P1 and P2 are free. It applies to the NEXT rolling start
    (it is armed when the formation begins) and stays until it is switched off (0). In memory: a manager restart forgets it."""
    _, rc = _control(server_id, sess)
    from app.live import racecontrol as live_rc
    if body.step_s > 0:
        live_rc.START_HOLD_STEP_S[server_id] = body.step_s
    else:
        live_rc.START_HOLD_STEP_S.pop(server_id, None)
    rc.audit("start_hold_config", step_s=body.step_s, executed=True)
    return {"step_s": body.step_s}


class RollingStyleIn(BaseModel):
    style: Literal["nascar", "f1"] = "nascar"
    adaptive_pace: bool = False


@control_router.put("/rolling-style")
def set_rolling_style(server_id: int, body: RollingStyleIn, sess: SessionDep) -> dict:
    """How the rolling start is run on this server, from the NEXT one: `nascar` (the pace car leads one lap and pits; the green comes on the restart line: the default) or `f1` (one formation lap, every car goes back
    to its slot behind the line and stands, a standing start). `adaptive_pace`: the pace car's speed follows the gap of the field behind it. In memory: a manager restart forgets both."""
    _, rc = _control(server_id, sess)
    from app.live import racecontrol as live_rc
    if body.style == "f1":
        live_rc.FORMATION_MODE[server_id] = "f1"
    else:
        live_rc.FORMATION_MODE.pop(server_id, None)
    if body.adaptive_pace:
        live_rc.PACE_ADAPT.add(server_id)
    else:
        live_rc.PACE_ADAPT.discard(server_id)
    rc.audit("rolling_style_config", style=body.style, adaptive_pace=body.adaptive_pace, executed=True)
    return {"style": body.style, "adaptive_pace": body.adaptive_pace}


class PitOkIn(BaseModel):
    car_id: int = Field(ge=0, le=255)
    allowed: bool = True


@control_router.post("/pit-ok")
def pit_ok(server_id: int, body: PitOkIn, sess: SessionDep) -> dict:
    """The pits are closed under a NASCAR caution: the director lets one car in (or takes the permission back). A car already judged for entering stays judged: clear its penalty by hand."""
    _, rc = _control(server_id, sess)
    if not rc.pit_exception(body.car_id, body.allowed):
        raise HTTPException(409, "no hay una amarilla de NASCAR en curso")
    return rc.snapshot()


class WinnerTestIn(BaseModel):
    name: str = Field(default="Piloto de prueba", min_length=1, max_length=40, pattern=r"^[^\"\\\x00-\x1f]+$")   # (the hub reads notices with a regex: no quotes or backslashes)


@control_router.post("/winner-test")
def winner_test(server_id: int, body: WinnerTestIn, sess: SessionDep) -> dict:
    """A FAKE winner notice (15 s) to see the hub's winner banner without finishing a race. Changes nothing else."""
    _, rc = _control(server_id, sess)
    rc.notify(f"GANADOR: {body.name}", "winner", ttl=15)
    log.info("winner-test: %s", body.name)
    return rc.snapshot()


class RestartIn(BaseModel):
    to_go: Literal[1, 2] = 1   # "one to go" / "two to go" (the rulebook's choose can come with either)


def _restart(inst, rc, to_go: int) -> dict:
    if rc.formation:   # (a rolling start: there is no caution to arm; the 'to go' brings the pace car in, which is what the first crossing does. The formation is one lap: 'two to go' is the same call)
        rc.pace_to_pits()
        log.info("restart called in the formation: %s to go", to_go)
        rc.audit("manual_to_go", to_go=to_go, flag=rc.flag, nascar_caution=False, formation=True, executed=True)
        _say(rc, "UNA PARA VERDE", "flag", hold="togo")
        return rc.snapshot()
    plan = rc.restart_plan(inst.acsp.field.snapshot(), to_go)
    if plan is None:
        if rc.flag not in CAUTION:
            raise HTTPException(409, "no hay una amarilla en curso")
        # a yellow / VSC / FCY with no NASCAR caution (no NASCAR armed, no pace car): nobody to place or lead, only the notice; the green stays the director's
        log.info("restart called: %s to go (plain %s, no NASCAR caution)", to_go, rc.flag)
        rc.audit("manual_to_go", to_go=to_go, flag=rc.flag, nascar_caution=False, executed=True)
        _say(rc, ("UNA" if to_go == 1 else "DOS") + " PARA VERDE", "flag", hold="togo")
        return rc.snapshot()
    order, waved, choosers = plan
    log.info("restart called: %s to go", to_go)
    _say(rc, ("UNA" if to_go == 1 else "DOS") + " PARA VERDE", "flag", hold="togo")
    if rc.caution and rc.caution.pace_only:
        return rc.snapshot()   # (no places or lanes to give outside NASCAR)
    for car in waved:
        _say(rc, "WAVE-AROUND: pasa al pace car y al líder, y ponte al final de la fila", "race", car, hold=f"wave-{car}")
    for i, car in enumerate(order, 1):
        _say(rc, f"REINICIO: P{i}" + (f" · CARRIL {random.choice(('INTERIOR', 'EXTERIOR'))}" if car in choosers else " · FILA INDIA: sin elección, al final de tu vuelta"), "race", car, hold=f"restart-{car}")   # (the manager hands each car that has the choice a lane AT RANDOM; the game cannot force it: it is a notice)
    return rc.snapshot()


@control_router.post("/restart")
def call_restart(server_id: int, body: RestartIn, sess: SessionDep) -> dict:
    """'To go' under a NASCAR caution: the wave-around cars are told to pass, every car gets its place in the restart and who may choose a lane. The green flag is still the director's."""
    inst, rc = _control(server_id, sess)
    return _restart(inst, rc, body.to_go)


def rolling_start(rc, cars: dict) -> bool:
    """A NASCAR race begins with its pace car connected: the rolling start (one formation lap behind it, then the 'one to go'). Without it the standing start goes on. True = the formation began."""
    rc.follow_pace_driver(slot_of(cars, rc.pace_guid))   # (he may have connected since the last check)
    from app.live import racecontrol as live_rc
    f1 = live_rc.FORMATION_MODE.get(rc.server_id) == "f1"
    if (rc.pace_car is not None or f1) and rc.start_formation():   # (an F1 start needs no pace car: the pole sitter leads)
        _say(rc, "ROLLING START: una vuelta de formación detrás del pace car" if rc.pace_car is not None else "VUELTA DE FORMACIÓN: sigue al poleman, sin adelantar", "flag")
        return True
    return False


def auto_caution(server_id: int, rc, car: int) -> None:
    """A car crossed the line under a caution: after the pace car's third lap with the track clear the 'to go' comes out by itself; at the sixth, if it is not clear, the director is told (the 'to go' is theirs)."""
    inst = _live(server_id)
    if not inst:
        return
    with _lock:   # the free pass car crosses the line: it is told to go to the back of the line (the order notices put it there)
        c = rc.caution
        free_now = bool(c and car == c.free_pass and not c.free_crossed and rc._is_race())
        if free_now:
            c.free_crossed = True
    if free_now:
        _say(rc, "FREE PASS: ponte al final de la fila", "race", car, hold="freepass-car")
    if rc.formation:
        if rc.formation_lap(car):
            _say(rc, "VUELTA DE FORMACIÓN COMPLETA: UNA PARA VERDE", "flag")
        return
    speeds = {i: v for i, c in inst.acsp.cars.items() if (v := speed_kmh(c)) is not None}
    with _lock:   # (the decision and the restart as one step: a director's 'to go' cannot slip in between and be overwritten)
        verdict = rc.caution_lap(car, speeds, time.time(), set(inst.acsp.cars), inst.acsp.field.samples())
        if verdict in ("pits", "pits+two"):
            _say(rc, PITS_OPEN, "flag", hold="pits")
        if verdict == "go":
            try:
                _restart(inst, rc, 1)
            except HTTPException:
                pass   # (the caution ended in between: nothing to restart)
        elif verdict in ("two", "pits+two"):
            try:
                _restart(inst, rc, 2)
            except HTTPException:
                pass   # (the caution ended in between: nothing to announce)
        elif verdict == "one":
            _say(rc, "UNA PARA VERDE", "flag", hold="togo")
        elif verdict == "warn":
            _say(rc, "La pista no se despeja tras 6 vueltas: el «to go» es manual", "flag")


@control_router.post("/penalties", status_code=201)
def add_penalty(server_id: int, body: PenaltyIn, sess: SessionDep, user: CurrentUser) -> dict:
    inst, rc = _control(server_id, sess)
    car = inst.acsp.cars.get(body.car_id)
    if not car:
        raise HTTPException(409, "that car is not on the server")
    if body.kind == "time":
        if body.seconds < 1:
            raise HTTPException(422, "a time penalty is 1 to 600 seconds")
        guid = str(car.get("driver_guid") or "")
        if not guid:
            raise HTTPException(409, "that car has no Steam ID: no penalty can be written")
        why = body.reason.strip() or "Sanción en vivo del director"
        sess.add(LiveDue(server_id=server_id, driver_guid=guid, driver_name=car.get("driver_name") or "", ts=time.time(), seconds=body.seconds, reason=why, created_by=user.username))
        sess.commit()
        raceaudit.record(server_id, "live_due_saved", due={"driver_guid": guid, "seconds": body.seconds, "reason": why, "by": user.username}, executed=True)
        _say(rc, f"SANCIÓN: +{body.seconds} s al resultado · {why}", "penalty", body.car_id)
        return {"kind": "time", "car_id": body.car_id, "seconds": body.seconds}
    if body.kind == "stopgo":
        if not 1 <= body.seconds <= STOPGO_MAX_S:
            raise HTTPException(422, f"a stop and go is 1 to {STOPGO_MAX_S} seconds")
        guid = str(car.get("driver_guid") or "")
        if not guid:
            raise HTTPException(409, "that car has no Steam ID: no penalty can be written")
        why = body.reason.strip()   # (what the director typed: empty is allowed, the notice then says only the penalty)
        due = LiveDue(server_id=server_id, driver_guid=guid, driver_name=car.get("driver_name") or "", ts=time.time(), kind="stopgo", seconds=body.seconds, reason="Stop & go no cumplido" + (f" · {why}" if why else ""), created_by=user.username)
        sess.add(due)
        sess.commit()
        sg = rc.add_stopgo(body.car_id, body.seconds, due.id)
        raceaudit.record(server_id, "live_due_saved", due={"driver_guid": guid, "kind": "stopgo", "seconds": body.seconds, "reason": why, "by": user.username}, executed=True)
        # (the hub takes the first word as the title and the rest as the reason: «PENALIZACIÓN: motivo · castigo», like every other penalty notice)
        _say(rc, f"PENALIZACIÓN: {why} · stop & go {body.seconds} s" if why else f"PENALIZACIÓN: stop & go {body.seconds} s · detente en boxes", "penalty", body.car_id)
        _settle_stopgos(sess, rc)   # (a stop and go this one replaced: its due is closed)
        return {"kind": "stopgo", "car_id": body.car_id, "seconds": body.seconds, "id": sg["id"]}
    p = rc.add_penalty(body.car_id, body.laps)
    _say(rc, f"PENALIZACIÓN: drive-through ({body.laps} vueltas)", "penalty", body.car_id)   # (only to him: nobody else needs to know)
    return p


@control_router.delete("/penalties/{penalty_id}", status_code=204)
def clear_penalty(server_id: int, penalty_id: int, sess: SessionDep) -> None:
    _, rc = _control(server_id, sess)
    if not rc.clear_penalty(penalty_id):
        raise HTTPException(404, "penalty not found")
    _settle_stopgos(sess, rc)


def vsc_refs_sync() -> None:
    """The reference laps of the VSC, between memory and the database (a worker thread: it blocks). A session on a track the state has not read yet takes the stored laps; a lap that was quicker than the stored one is
    written (one row per track layout and car model). Never raises: a lap not kept now is kept at the next one."""
    from app import vscrefs
    for inst in supervisor.live():
        rc = state_of(inst.server_id, True, inst.acsp.session)
        key = vscrefs.key_of(inst.acsp.session)
        if not rc or not key:
            continue
        try:
            if rc.ref_key != key:   # (read first: the laps learned here and not saved yet go after the stored window)
                known = vscrefs.load(*key)
                with _lock:
                    rc.reflaps.merge(known)
                    rc.ref_key = key
            with _lock:
                fresh = rc.reflaps.take_fresh()
            if fresh:
                try:
                    vscrefs.save(*key, fresh)
                except Exception:
                    with _lock:
                        for model, laps in fresh.items():
                            rc.reflaps.fresh[model] = laps + rc.reflaps.fresh.get(model, [])   # (tried again at the next tick)
                    raise
        except Exception:
            log.exception("vsc refs: could not sync server %s", inst.server_id)


_flag_looked: set[int] = set()   # servers whose flag file this process has already looked at once
_flag_saved: dict[int, tuple] = {}   # server id -> (what was last written, when): the director's flag is saved to disk so a restarted manager can put it back


def _flag_file(server_id: int) -> Path:
    return Path(settings.data_dir) / "instances" / str(server_id) / "rc_flag.json"


def _session_key(session) -> list:
    s = session if isinstance(session, dict) else {}
    return [s.get(k) for k in ("session_index", "session_type", "track", "track_config", "name")]


def flag_plan(server_id: int, rc, session, now: float):
    """In memory only: what the flag file needs now -> ("restore"|"write"|"clear", payload) or None. The disk is touched by `flag_do`, off the event loop."""
    if not getattr(rc, "_restore_tried", False):
        if not (isinstance(session, dict) and session.get("track")):
            return None   # (the server has not told its session yet: an empty key would throw a good file away)
        rc._restore_tried = True
        if server_id in _flag_looked:
            _flag_saved.pop(server_id, None)
            return "clear", None   # (a session that began while this manager was alive, a restart of it included: the file is the one before, never put back)
        _flag_looked.add(server_id)   # (a manager that has just started looks ONCE, for the flag of the session it finds running)
        return "restore", _session_key(session)
    view = rc.restore_view()
    if view is None:
        return ("clear", None) if _flag_saved.pop(server_id, None) is not None else None
    key = _session_key(session)
    sig = json.dumps([view, key], sort_keys=True)
    last = _flag_saved.get(server_id)
    if last and last[0] == sig and now - last[1] < 30:   # (rewritten every 30 s while it stands: the age says how long ago the manager was last alive)
        return None
    _flag_saved[server_id] = (sig, now)
    return "write", {**view, "key": key, "at": now}


def flag_do(server_id: int, rc, action: str, payload, now: float) -> bool:
    from app.live.racecontrol import restore_flag
    path = _flag_file(server_id)
    try:
        if action == "write":
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(payload))
            os.replace(tmp, path)
        elif action == "clear":
            path.unlink(missing_ok=True)
        else:   # restore
            _flag_saved.pop(server_id, None)   # (whatever was written before this look is not known to be on the disk any more)
            try:
                saved = json.loads(path.read_text())
            except (OSError, ValueError):
                return False
            if not isinstance(saved, dict) or saved.get("key") != payload:   # (another session: that flag is history)
                path.unlink(missing_ok=True)
                return False
            inst = supervisor.get(server_id)
            field = getattr(getattr(inst, "acsp", None), "field", None)
            done = restore_flag(rc, saved, now, field=field)
            if done and saved.get("caution") is True:   # the owner's rule: every driver is told, and the green comes by itself
                _say(rc, "El sistema se reinició: SIGUE LA AMARILLA detrás del pace car. Se avisará «2 para verde» y «1 para verde»; la verde llega sola", "race", -1, hold="restored")
            return done
    except OSError:
        log.exception("the flag file of server %s could not be %s", server_id, action)
    return False


async def monitor_forever() -> None:
    """Judges every VSC when its grace ends (one loop for all servers, started by the app's lifespan)."""
    while True:
        try:
            now = time.time()
            anticheat_action.tick(supervisor.live())
            finish_nascar(now)
            plain_white_tick(now)
            plain_finish_tick(now)
            await stop_saved_races(now)
            caution_tick(now)
            from app.league import neutralization_rule, neutralization_rule_stale
            for inst in supervisor.live():
                if neutralization_rule_stale(inst.server_id):
                    await asyncio.to_thread(neutralization_rule, inst.server_id)
            for sid in flag_modes_stale_servers():
                await asyncio.to_thread(flag_modes_of, sid)
            for sid in blue_stale_servers():
                await asyncio.to_thread(flag_rules_of, sid)
            for sid in drs_stale_servers():
                await asyncio.to_thread(drs_rule_of, sid)
            if supervisor.live():
                await asyncio.to_thread(vsc_refs_sync)
            for sid in give_back_stale_servers():
                await asyncio.to_thread(give_back_rule_of, sid)   # (the league's rule, from the database, off the event loop)
            from app.league import cut_rule_stale
            for inst in supervisor.live():
                if cut_rule_stale(inst.server_id):
                    await asyncio.to_thread(cut_rule_of, inst.server_id)
                rc = state_of(inst.server_id, True, inst.acsp.session)
                if rc:
                    todo = flag_plan(inst.server_id, rc, inst.acsp.session, now)
                    if todo:
                        await asyncio.to_thread(flag_do, inst.server_id, rc, todo[0], todo[1], now)
                if rc and _sanctioned(inst):
                    from app.live.racecontrol import cut_rule_peek
                    rule = cut_rule_peek(inst.server_id)
                    with _lock:
                        cars = set(rc.cuts_client) | set(rc.cuts_server)
                    for car in cars:
                        guid = (inst.acsp.cars.get(car) or {}).get("driver_guid")
                        if guid:
                            rc.add_cuts(car, 0, False, rule, str(guid))
            try:
                if dues_pending("cut"):   # (an in-memory look: no thread is borrowed four times a second to find nothing)
                    await asyncio.to_thread(save_cut_dues)
            except Exception:
                log.exception("cuts: pending rounds could not be saved; retained for retry")
            try:
                if dues_pending("flag"):   # (an in-memory look: no thread is borrowed four times a second to find nothing)
                    await asyncio.to_thread(save_flag_dues)
            except Exception:
                log.exception("flags: pending sanctions could not be saved; retained for retry")
            try:
                if dues_pending("drs"):   # (an in-memory look: no thread is borrowed four times a second to find nothing)
                    await asyncio.to_thread(save_drs_dues)
            except Exception:
                log.exception("drs: pending offences could not be saved; retained for retry")
            try:
                from app.live.racecontrol import acknowledge_neutral_dues
                n_save, n_drop = neutral_rows_to_save()
                if n_drop:
                    log.warning("neutral: %s time penalties dropped (the slot changed hands or the server stopped): %s", len(n_drop), n_drop)
                    acknowledge_neutral_dues(n_drop)
                if n_save:
                    await asyncio.to_thread(save_neutral_dues, n_save)
                    acknowledge_neutral_dues(n_save)   # (only after the commit: a failure keeps them for the next look)
                    announce_neutral(n_save)
            except Exception:
                log.exception("neutral: pending time penalties could not be saved; retained for retry")
            drs_tick(now)
            _unsaved_dues.extend(give_back_tick(now))
            if len(_unsaved_dues) > MAX_UNSAVED_DUES:   # (a database that has been down for minutes: what does not fit is logged whole, never dropped silently)
                log.error("give-back: too many penalties waiting to be saved, dropping the oldest: %s", _unsaved_dues[:-MAX_UNSAVED_DUES])
                del _unsaved_dues[:-MAX_UNSAVED_DUES]
            if _unsaved_dues:
                batch = list(_unsaved_dues)
                try:
                    await asyncio.to_thread(save_dues, batch)
                    del _unsaved_dues[:len(batch)]   # (only after it is written: a failure keeps them for the next tick)
                except Exception:   # noqa: BLE001 - kept and tried again; the loop must not stop
                    log.exception("give-back: %s penalties could not be saved, they will be tried again", len(batch))
            incident_tick(now)
            autoflags_tick(now)
            pace_car_check()
        except Exception:   # a bug here must not stop the loop: the next tick tries again
            log.exception("race control monitor")
        await asyncio.sleep(MONITOR_EVERY)


@control_router.get("/audit")
def audit_view(server_id: int, sess: SessionDep, since: datetime | None = None, limit: int = Query(default=100, ge=1, le=1000)) -> dict:
    _get(sess, server_id)
    stamp = (since.replace(tzinfo=UTC) if since.tzinfo is None else since.astimezone(UTC)).isoformat() if since else None
    return raceaudit.read(server_id, stamp, limit)
