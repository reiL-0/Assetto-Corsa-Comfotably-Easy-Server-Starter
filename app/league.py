"""Leagues: the roster of a championship (by Steam ID), the practice requirement and the closed entry list built from them.

A league is a `Championship` (points table in app/championship.py, penalty catalogue in app/penalties.py) plus a roster of
`LeagueMember`s. An `Event` with `league_id` runs with the roster as its entry list, locked, whoever the preset had: `session_for`
builds it each time the event is loaded (schedule start, wake, manual run), so the practice requirement is judged at that moment.
A driver can be suspended (`LeagueSuspension`): banned until lifted, out for some days, out for the next N races, kept from qualifying
for N races (kicked while the server is in qualifying, `qualy_banned`, so they start last), or sent back N grid places counted from
where they qualified (`count_results` turns each counted Qualify result into a `Penalty` of kind grid; what does not fit, because the
driver is already near the back, is carried to the next race). Cars that do not race (`LeagueMember.non_racing`: safety car, race
director, caster) never count for any of this.

Practice = valid laps (no track cuts, `Activity.cuts == 0`) logged for the driver's Steam ID in the last `practice_days` days, on any
server and track. Laps logged before `cuts` was recorded have none and do not count.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import threading

import time
from datetime import timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException
from typing import Literal, NamedTuple

from pydantic import BaseModel, Field, field_validator, model_validator
from sqlmodel import Session, func, select

from app import carfamilies, content, discord, endurance, metrics
from app.db import SessionDep
from app.config import settings
from app.auth import CurrentUser
from app.db import engine
from app.leaguelock import lock as league_lock, serialized
from app.stewards.auto import _event_rules, apply_off, cut_notices, cut_penalties, drs_penalties, flag_penalties, give_back_penalties, live_penalties, neutral_penalties
from app.live.raceaudit import record
from app.models import Activity, Championship, ChampionshipEvent, Event, LeagueMember, LeagueSuspension, Penalty, Schedule, Server
from app.results import join_guids_for, parse_result_file
from app.schemas.servers import EntryIn, SessionIn, _folder_name, _setup_name

log = logging.getLogger("acmanager.league")

router = APIRouter(prefix="/championships/{championship_id}", tags=["leagues"])


class MemberIn(BaseModel):
    guid: str = Field(pattern=r"^\d{17}$")
    name: str = Field(default="", max_length=60)
    team: str = Field(default="", max_length=60)
    car: str = Field(default="", max_length=80)
    exempt: bool | None = None   # an admin lets this driver in whatever the practice requirement says; None = keep what is saved (False for a new driver)
    elo_exempt: bool | None = None   # not held to an ELO requirement (invited driver); None = keep what is saved
    non_racing: bool | None = None  # safety car, race director, caster: on the entry list, but not racing; None = keep what is saved (False for a new driver)
    in_pits: bool | None = None   # with non_racing: director / caster, spectator slot (start in the pits, not on the grid); False = the pace car, in front; None = keep what is saved (an older panel does not send it)
    number: str | None = Field(default=None, pattern=r"^[0-9]{0,3}$")   # the driver's number, 0-3 ASCII digits as text; None = keep what is saved (an older panel does not send it); "" = clear it
    skin: str | None = Field(default=None, max_length=80)   # None = keep what is saved (an older panel does not send it); "" = clear it
    fixed_setup: str | None = Field(default=None, max_length=80)   # same: None keeps, "" clears

    _skin = field_validator("skin")(lambda v: v if v is None else _folder_name(v))
    _setup = field_validator("fixed_setup")(lambda v: v if v is None else _setup_name(v))


class MemberOut(MemberIn):
    exempt: bool = False
    non_racing: bool = False
    elo_exempt: bool = False
    in_pits: bool = False
    number: str = ""
    skin: str = ""
    fixed_setup: str = ""
    laps: int  # valid laps in the practice window, now
    eligible: bool


class PreviewEntriesIn(BaseModel):
    cars: list[str] = Field(default_factory=list)
    team_cars: bool = False
    spectator_slots: int = Field(default=0, ge=0, le=20)
    endurance_off: bool = False
    car_setups: dict[str, str] = Field(default_factory=dict)
    left_out: list[str] = Field(default_factory=list, max_length=200)

    @field_validator("car_setups")
    @classmethod
    def _setups_ok(cls, v: dict[str, str]) -> dict[str, str]:
        for name in v.values():
            _setup_name(name)
        return v


class PreviewEntryOut(BaseModel):
    model: str
    driver_name: str
    team: str
    guid: str
    skin: str
    fixed_setup: str
    spectator: bool


class ExcludedMemberOut(BaseModel):
    guid: str
    name: str
    reason: Literal["suspended", "practice", "removed"]
    laps: int
    needed: int


class PreviewEntriesOut(BaseModel):
    entries: list[PreviewEntryOut]
    excluded: list[ExcludedMemberOut]
    error: str | None = None


class RosterPlan(NamedTuple):
    entries: list[EntryIn]
    excluded: list[ExcludedMemberOut]
    error: str | None
    error_status: int | None


async def settle_metrics() -> None:
    """Before an async caller decides eligibility from the lap log: the laps received through the UDP writer thread (app/metrics.py) are written first.
    Runs the wait in a thread (the event loop never blocks) and says so if the writer could not catch up (the counts may then miss the newest laps)."""
    if not await asyncio.to_thread(metrics.flush, 2):
        log.warning("eligibility decided with %s metric event(s) still unwritten", metrics.stats()["queued"])


def valid_laps(sess: Session, guid: str, since: float, until: float) -> int:
    return sess.exec(select(func.count()).select_from(Activity).where(
        Activity.kind == "lap", Activity.guid == guid, Activity.cuts == 0, Activity.ts >= since, Activity.ts <= until)).one()


def is_eligible(c: Championship, m: LeagueMember, laps: int) -> bool:
    return not c.practice_required or m.exempt or m.non_racing or laps >= c.practice_laps


def _league(sess: Session, championship_id: int, writing: bool = False) -> Championship:
    c = sess.get(Championship, championship_id)
    if not c:
        raise HTTPException(404, "championship not found")
    if writing and c.archived_at:
        raise HTTPException(409, "league archived: it no longer takes changes")
    return c


def _status(sess: Session, c: Championship, m: LeagueMember, at: float) -> MemberOut:
    laps = valid_laps(sess, m.guid, at - c.practice_days * 86400, at)
    return MemberOut(guid=m.guid, name=m.name, team=m.team, car=m.car, skin=m.skin, fixed_setup=m.fixed_setup, number=m.number, exempt=m.exempt, elo_exempt=m.elo_exempt, non_racing=m.non_racing, in_pits=m.in_pits, laps=laps, eligible=is_eligible(c, m, laps))


@router.get("/members", response_model=list[MemberOut])
def list_members(championship_id: int, sess: SessionDep) -> list[MemberOut]:
    """The roster with each driver's valid laps in the window and whether they would be let in if the event started now."""
    c, now = _league(sess, championship_id), time.time()
    rows = sess.exec(select(LeagueMember).where(LeagueMember.championship_id == championship_id).order_by(LeagueMember.name)).all()
    return [_status(sess, c, m, now) for m in rows]


@router.post("/members", response_model=MemberOut)
@serialized
def add_member(championship_id: int, body: MemberIn, sess: SessionDep) -> MemberOut:
    """Add a driver or update the one with that Steam ID."""
    c = _league(sess, championship_id, writing=True)
    fields, old = body.model_dump(), sess.get(LeagueMember, (championship_id, body.guid))
    for k, empty in (("skin", ""), ("fixed_setup", ""), ("in_pits", False), ("number", ""), ("elo_exempt", False), ("exempt", False), ("non_racing", False)):   # not sent = what was saved stays
        if fields[k] is None:
            fields[k] = getattr(old, k) if old else empty
    for k in ("team", "car"):   # same for these two: a write that does not name them (the Grid roster feed sends name and team only) leaves them as they are
        if old and k not in body.model_fields_set:
            fields[k] = getattr(old, k)
    fields["car"] = next((fid for fid, f in carfamilies.load().items() if fields["car"] in f["variants"].values()), fields["car"])   # (a roster keeps the family, not one variant's folder)
    if fields["number"] and not fields["non_racing"] and (old is None or old.number != fields["number"]):   # a number is one car's on the board ("07" and "7" are the same number); the one already saved may stay, and a car that does not race holds none
        taken = sess.exec(select(LeagueMember).where(LeagueMember.championship_id == championship_id, LeagueMember.guid != body.guid, LeagueMember.non_racing == False, LeagueMember.number != "")).all()  # noqa: E712
        same = lambda n: n.lstrip("0") or "0"   # (text compare: whatever an old row holds cannot raise)
        if any(same(m.number) == same(fields["number"]) for m in taken):
            raise HTTPException(409, f"number taken: {same(fields['number'])} is another driver's on this roster")
    if fields["fixed_setup"] and not (content.setups_dir() / f"{fields['fixed_setup']}.ini").is_file():
        raise HTTPException(400, f"setup not uploaded: {fields['fixed_setup']}")
    m = sess.merge(LeagueMember(championship_id=championship_id, **fields))
    sess.commit()
    return _status(sess, c, m, time.time())


@router.delete("/members/{guid}", status_code=204)
@serialized
def remove_member(championship_id: int, guid: str, sess: SessionDep) -> None:
    _league(sess, championship_id, writing=True)
    m = sess.get(LeagueMember, (championship_id, guid))
    if not m:
        raise HTTPException(404, "driver not on the roster")
    sess.delete(m)
    sess.commit()


@router.post("/preview-entries", response_model=PreviewEntriesOut)
async def preview_entries(championship_id: int, body: PreviewEntriesIn) -> PreviewEntriesOut:
    """The entry list and excluded drivers a league race started now would use (read-only: no writes, no Discord alerts)."""
    await settle_metrics()

    def _compute() -> PreviewEntriesOut:
        with Session(engine) as sess:
            c = _league(sess, championship_id)
            plan = roster_entries(
                sess, c, time.time(), body.cars,
                team_cars=body.team_cars, spectator_slots=body.spectator_slots,
                endurance_off=body.endurance_off, car_setups=body.car_setups, left_out=body.left_out,
            )
            return PreviewEntriesOut(
                entries=[PreviewEntryOut(model=e.model, driver_name=e.driver_name, team=e.team, guid=e.guid, skin=e.skin, fixed_setup=e.fixed_setup, spectator=e.spectator) for e in plan.entries],
                excluded=plan.excluded,
                error=plan.error,
            )

    return await asyncio.to_thread(_compute)


def roster_entries(
    sess: Session,
    c: Championship,
    at: float,
    cars: list[str],
    *,
    team_cars: bool = False,
    spectator_slots: int = 0,
    endurance_off: bool = False,
    car_setups: dict[str, str] | None = None,
    left_out: list[str] = (),
) -> RosterPlan:
    """Compute the locked entry list, the excluded drivers and any start-blocking error for league `c` at `at` (read-only: no writes, no HTTPException, no Discord alerts)."""
    ok, out, suspended, removed = [], [], [], []
    out_of_races = {x.guid: x for x in active_suspensions(sess, c.id, ("ban", "time", "races"), at)}
    for m in sess.exec(select(LeagueMember).where(LeagueMember.championship_id == c.id).order_by(LeagueMember.name)).all():
        st = _status(sess, c, m, at)
        if m.guid in out_of_races and not m.non_racing:
            suspended.append(st)
        elif m.guid in left_out:
            removed.append(st)
        else:
            (ok if st.eligible else out).append(st)
    needed = c.practice_laps if c.practice_required else 0
    excluded = [
        *(ExcludedMemberOut(guid=m.guid, name=m.name, reason="suspended", laps=m.laps, needed=needed) for m in suspended),
        *(ExcludedMemberOut(guid=m.guid, name=m.name, reason="practice", laps=m.laps, needed=needed) for m in out),
        *(ExcludedMemberOut(guid=m.guid, name=m.name, reason="removed", laps=m.laps, needed=needed) for m in removed),
    ]
    if c.archived_at:
        return RosterPlan([], excluded, f"league {c.name!r} is archived: its events can no longer run", 409)
    if not ok:
        return RosterPlan([], excluded, f"league {c.name!r}: no driver is eligible (roster empty or practice requirement not met)", 409)
    if len(ok) > 50 and not (not endurance_off and (team_cars or spectator_slots)):   # (those two shrink the list: the slots are counted below)
        return RosterPlan([], excluded, f"league {c.name!r}: {len(ok)} drivers; a server takes 50", 409)
    if not cars:
        return RosterPlan([], excluded, "a league event needs cars", 422)
    ok.sort(key=lambda m: (m.non_racing and m.in_pits, not m.non_racing))   # (the entry list is the grid when there is no qualifying: the pace car goes in front, the casters at the back (they sit in the pits, no gap at the front), not wherever their name falls; stable, so the rest keep their order)
    event_setups = car_setups or {}
    kin: dict[str, list[str]] = {}   # family id or variant folder -> the family id and all its folders
    for fid, f in carfamilies.load().items():
        group = [fid, *f["variants"].values()]
        for car in group:
            kin.setdefault(car, []).extend(group)   # (a folder in two families keeps both, the first one first)
    entries = []
    for m in ok:   # the driver's own setup, else the league's rule for the car, else the event's
        own = next((car for car in (m.car, *kin.get(m.car, ())) if car in cars), None)   # (the member's car, or the one of the same family this event runs)
        model = own or cars[0]
        setup = m.fixed_setup or next((s[car] for s in (c.car_setups or {}, event_setups) for car in (model, *kin.get(model, ())) if s.get(car)), "")
        entries.append(EntryIn(model=model, driver_name=m.name, team=m.team, guid=m.guid, skin=m.skin if own else "", fixed_setup=setup, spectator=m.non_racing and m.in_pits))   # a skin belongs to the driver's own car
    entries = endurance.share_cars(entries, team_cars and not endurance_off, 0 if endurance_off else spectator_slots)
    if len(entries) > 50:
        return RosterPlan([], excluded, f"league {c.name!r}: {len(entries)} slots; a server takes 50", 409)
    return RosterPlan(entries, excluded, None, None)


def session_for(sess: Session, ev: Event, at: float, *, notify: bool = True) -> SessionIn:
    """The event's session as it must be loaded at `at` (unix s): for a league event, the roster's eligible drivers as a locked
    entry list; for any other event, the saved session untouched. 409 when nobody is eligible or the roster does not fit."""
    s = SessionIn.model_validate({k: v for k, v in ev.data.items() if k not in ("cuts_rule", "drs_rule", "hot_league_id", "hot_practice")}, context={"stored": True})   # (an event has its own league)
    from app.rulebook import CutRule, DrsRule
    c = sess.get(Championship, ev.league_id) if ev.league_id else None
    if not c:
        if "cuts_rule" not in ev.data and not ev.data.get("drs_rule"):
            return s
        from app.rulebook import Rulebook
        snapshot = Rulebook()
        snapshot.detectors.cuts = CutRule.model_validate(ev.data["cuts_rule"]) if ev.data.get("cuts_rule") is not None else None
        snapshot.detectors.drs = DrsRule.model_validate(ev.data["drs_rule"]) if ev.data.get("drs_rule") else None
        snapshot.detectors.give_back.enabled = False
        return s.model_copy(update={"rulebook_league_id": None, "rulebook_event_id": ev.id, "rulebook_snapshot": snapshot,
                                    "rulebook_revision": hashlib.sha256(snapshot.model_dump_json().encode()).hexdigest()})
    cars = s.cars or sorted({e.model for e in s.entries})
    plan = roster_entries(
        sess, c, at, cars,
        team_cars=s.team_cars, spectator_slots=s.spectator_slots,
        endurance_off=s.endurance_off, car_setups=s.car_setups, left_out=s.left_out,
    )
    if plan.error:
        raise HTTPException(plan.error_status or 409, plan.error)
    suspended = [m for m in plan.excluded if m.reason == "suspended"]
    out = [m for m in plan.excluded if m.reason == "practice"]
    if suspended and notify:
        discord.alert(f"⛔ **{c.name}** · {ev.title}: suspendidos, quedan fuera de la lista: " + ", ".join(m.name or m.guid for m in suspended))
    if out and notify:
        discord.alert(f"⚠️ **{c.name}** · {ev.title}: quedan fuera de la lista por no cumplir la práctica ({c.practice_laps} vueltas válidas en {c.practice_days} días): "
                      + ", ".join(f"{m.name or m.guid} ({m.laps}/{c.practice_laps})" for m in out))
    entries = plan.entries
    from app.rulebook import effective
    snapshot = effective(c).model_copy(deep=True)
    if "cuts_rule" in ev.data:
        snapshot.detectors.cuts = CutRule.model_validate(ev.data["cuts_rule"]) if ev.data["cuts_rule"] is not None else None
        if snapshot.overrides is not None and snapshot.detectors.cuts is not None and "cuts" not in snapshot.overrides:
            snapshot.overrides.append("cuts")
    if ev.data.get("drs_rule"):   # the event's own DRS rules win over the league's
        snapshot.detectors.drs = DrsRule.model_validate(ev.data["drs_rule"])
        if snapshot.overrides is not None and "drs" not in snapshot.overrides:
            snapshot.overrides.append("drs")
    apply_off(snapshot, s.cuts_off, s.drs_off)   # (the result is counted under `_event_rules`, which says the same)
    revision = hashlib.sha256(snapshot.model_dump_json().encode()).hexdigest()
    return s.model_copy(update={"rulebook_revision": revision, "rulebook_league_id": c.id, "rulebook_event_id": ev.id, "rulebook_snapshot": snapshot, "entries": entries, "locked": True, "pickup": any(";" in e.guid and not e.spectator for e in entries), "cars": cars})   # (a shared car needs pickup: Content Manager only waits for a car there, and without it acServer sits a second driver in the SAME slot)


def active_suspensions(sess: Session, championship_id: int, kinds: tuple[str, ...], at: float, guid: str | None = None) -> list[LeagueSuspension]:
    q = select(LeagueSuspension).where(LeagueSuspension.championship_id == championship_id, LeagueSuspension.active, LeagueSuspension.kind.in_(kinds))
    if guid:
        q = q.where(LeagueSuspension.guid == guid)
    return [x for x in sess.exec(q).all() if x.kind != "time" or (x.until or 0) > at]


def qualy_banned(server_id: int, guid: str) -> bool:
    """Is this driver kept from qualifying on this server right now? The server must be running a league event (its schedule is running)."""
    with Session(engine) as s:
        sc = s.exec(select(Schedule).where(Schedule.server_id == server_id, Schedule.state.in_(("running", "hot")))).first()
        ev = s.get(Event, sc.event_id) if sc else None
        return bool(ev and ev.league_id and active_suspensions(s, ev.league_id, ("qualy",), time.time(), guid))


def _applied_rulebook(sess: Session, server_id: int, c: Championship | None, ev: Event | None = None):
    from app.rulebook import Rulebook
    server = sess.get(Server, server_id)
    applied = (server.session or {}) if server else {}
    snapshot = applied.get("rulebook_snapshot")
    if c is None and ev is None:
        return None
    if snapshot and ((c and applied.get("rulebook_league_id") in (None, c.id) and
                      (ev is None or applied.get("rulebook_event_id") in (None, ev.id))) or
                     (ev and c is None and applied.get("rulebook_event_id") == ev.id and applied.get("rulebook_league_id") is None)):
        return Rulebook.model_validate(snapshot)
    if c:
        return _event_rules(c, ev)
    return None


def rulebook_overrides(rb) -> list[str]:
    """The sections of a rulebook that decide over the SERVER's (what `effective_rules` lets the league decide): when `rb.overrides` is set, that exact list; otherwise (legacy rulebooks) a detector section that
    is not the default, and the whole neutralization (it is taken from any legacy rulebook that applies, even with every value at its default: the server's own neutralization settings are not used while its event runs)."""
    if rb.overrides is not None:
        return list(rb.overrides)
    from app.rulebook import Detectors
    plain = Detectors()
    return [n for n in Detectors.model_fields if n != "required_apps" and getattr(rb.detectors, n) != getattr(plain, n)] + ["neutralization"]


def running_league_overrides(sess: Session, server_id: int) -> dict | None:
    """{league, sections}: the league whose event runs on this server now and the sections of its rulebook that override the server's; None when no league event runs here."""
    sc = sess.exec(select(Schedule).where(Schedule.server_id == server_id, Schedule.state.in_(("running", "hot")))).first()
    ev = sess.get(Event, sc.event_id) if sc else None
    c = sess.get(Championship, ev.league_id) if ev and ev.league_id else None
    rb = _applied_rulebook(sess, server_id, c, ev) if c else None
    return {"league": c.name, "league_id": c.id, "sections": rulebook_overrides(rb)} if rb else None


def counted_rules(sess: Session, server_id: int, c: Championship, ev: Event | None, sc: Schedule | None = None):
    """The rules a result is counted under: the ones FROZEN when the session started, so a rulebook edited between the start of the race and the counting cannot change a result already run. In order: what the server applied
    for this very event of THIS league (the latest apply of it, from the scheduler, the panel or a wake); else the snapshot kept on the schedule of that run (the next event applied on the server does not touch it); else
    today's league/event settings (an old row, a result attached by hand to another league, a practice). Never a snapshot of another league's event: its rulebook is not this league's."""
    from app.rulebook import Rulebook
    if ev is None or ev.league_id != c.id:
        return _event_rules(c, ev)
    server = sess.get(Server, server_id)
    applied = (server.session or {}) if server else {}
    if applied.get("rulebook_snapshot") and applied.get("rulebook_event_id") == ev.id and applied.get("rulebook_league_id") == c.id:
        return Rulebook.model_validate(applied["rulebook_snapshot"])
    if sc is not None and sc.event_id == ev.id and sc.rulebook_snapshot:
        return Rulebook.model_validate(sc.rulebook_snapshot)
    return _event_rules(c, ev)


class _ManualCutRule(dict):
    """Server-only rule snapshot: metadata stays outside the hub JSON keys."""

    live_only = True


class _ManualDrsRule(dict):
    """A manual session's DRS rule: the drive-through is live only (no result penalty), like its cuts."""

    live_only = True


DEFAULT_CUT_RULE = {"max": 2, "per": 1, "step": 5, "cap": 600, "ladder": [0, 5, 5, 10]}


_EFFECTIVE: dict[int, tuple[float, dict]] = {}   # server id -> (when it was read, everything the live race control takes from the rules)
_cut_rule_lock = threading.Lock()
CUT_RULE_TTL = 30.0
FLAG_RULE_KINDS = ("blue", "yellow", "meatball", "black", "red")
FLAG_MODE_KINDS = ("blue", "danger", "yellow", "meatball", "black", "red")


def invalidate_rule_cache(server_id: int) -> None:
    """An applied session, or new rules of the server, have a new snapshot; discard what was read."""
    with _cut_rule_lock:
        _EFFECTIVE.pop(server_id, None)


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def server_detectors(server: Server | None):
    """The detectors of a SERVER, with no league: the category preset (`rules.preset`, one of app/rulebook.py PRESETS) under the server's own settings (`rules.detectors`, only what it changed), under the
    cuts and DRS rule of the session being set up (`session.cuts_rule` / `session.drs_rule`: «only for this session», the most specific, so it wins over the server). Plain `Detectors()` (everything live)
    when it has nothing. Returns (detectors, the keys the server set itself)."""
    from app.rulebook import PRESETS, CutRule, Detectors, DrsRule
    rules = (server.rules or {}) if server else {}
    session = (server.session or {}) if server else {}
    preset = PRESETS.get(rules.get("preset") or "")
    own = rules.get("detectors") or {}
    det = Detectors.model_validate(_deep_merge(preset.detectors.model_dump() if preset else {}, own))
    if session.get("cuts_rule") is not None:
        det.cuts = CutRule.model_validate(session["cuts_rule"])
    if session.get("drs_rule") is not None:
        det.drs = DrsRule.model_validate(session["drs_rule"])
    return det, set(own) | (preset.detectors.model_fields_set if preset else set())


def effective_rules(server_id: int) -> dict:
    """EVERYTHING the live race control takes from the rules of this server, from ONE read of the database and ONE cache (CUT_RULE_TTL): from a request thread or a worker, never the event loop.
    Layers, each over the one before: the defaults (everything live) < the category preset < the server's own settings < the rulebook of the league event running on it (its cuts and DRS only when it has
    them: a league that says nothing about DRS does not switch the server's off). No event running = the server's rules, which always apply: sessions are sanctioned whoever starts them, with or without a league.
    {cut, give_back, drs, flag_rules, flag_modes, neutralization}."""
    hit = _EFFECTIVE.get(server_id)
    if hit and time.time() - hit[0] < CUT_RULE_TTL:
        return hit[1]
    with _cut_rule_lock:   # (one read at a time: requests that find the cache stale together do not all go to the database, and an older read never replaces a newer one)
        hit = _EFFECTIVE.get(server_id)
        if hit and time.time() - hit[0] < CUT_RULE_TTL:
            return hit[1]
        with Session(engine) as s:
            sc = s.exec(select(Schedule).where(Schedule.server_id == server_id, Schedule.state.in_(("running", "hot")))).first()
            ev = s.get(Event, sc.event_id) if sc else None
            c = s.get(Championship, ev.league_id) if ev and ev.league_id else None
            rb = _applied_rulebook(s, server_id, c, ev)
            server = s.get(Server, server_id)
            own, set_here = server_detectors(server)
            over = set(rb.overrides) if rb and rb.overrides is not None else None
            det = rb.detectors.model_copy(deep=True) if rb else own
            cut_from_server = drs_from_server = rb is None   # (a rule the SERVER brings is live only: no penalty goes to a league's results from it)
            if rb:
                det.required_apps = own.required_apps
                if over is None:   # legacy rulebook: the league decides only what it says: a section it left as the default (or, cuts and DRS, empty) is the server's
                    plain = type(det)()
                    for name in type(det).model_fields:
                        if name != "required_apps" and getattr(det, name) == getattr(plain, name):
                            setattr(det, name, getattr(own, name))
                    cut_from_server, drs_from_server = rb.detectors.cuts is None and own.cuts is not None, rb.detectors.drs is None and own.drs is not None
                else:   # explicit overrides: ONLY listed sections come from the league (even at their default, or None for cuts/drs)
                    for name in type(det).model_fields:
                        if name != "required_apps" and name not in over:
                            setattr(det, name, getattr(own, name))
                    cut_from_server, drs_from_server = "cuts" not in over, "drs" not in over
            league_neutral = rb is not None and (over is None or "neutralization" in over)
            if league_neutral:
                neutral = rb.neutralization.model_dump()
                neutral["rulebook_revision"] = (server.session or {}).get("rulebook_revision") if server else None
            else:   # no league (or league does not override neutralization): the category preset under the server's own settings (live by default, like every other rule of the server)
                from app.rulebook import PRESETS, Neutralization
                srules = (server.rules or {}) if server else {}
                preset = PRESETS.get(srules.get("preset") or "")
                neutral = Neutralization.model_validate(_deep_merge(preset.neutralization.model_dump() if preset else {}, srules.get("neutralization") or {})).model_dump()
                neutral["rulebook_revision"] = None
            if (server.session or {}).get("nascar") if server else False:
                neutral["mode"] = "off"   # stages = a NASCAR race, whatever the league says: NASCAR has its own cautions (app/live/caution.py) and no automatic VSC/FCY touches it
            neutral["category"] = (server.session or {}).get("category") or (server.rules or {}).get("preset") or "" if server else ""
            neutral["caution"] = det.caution.model_dump()
            neutral["vsc"] = det.vsc.model_dump()   # (how the automatic VSC/FCY is run: the server's, a league only when its rulebook says something else)
            cut = det.cuts
            cut_rule = None if (over is not None and "cuts" in over and cut is None) else _ManualCutRule(DEFAULT_CUT_RULE)
            if cut:
                cut_rule = {"max": cut.tolerance, "per": cut.cuts_per_step, "step": cut.step_seconds, "cap": min(cut.max_seconds, neutral["max_auto_time_penalty_s"]) if rb and not cut_from_server else cut.max_seconds}
                if cut.ladder is not None:
                    cut_rule["ladder"] = list(cut.ladder)
                if cut_from_server:
                    cut_rule = _ManualCutRule(cut_rule)
            league_gb = rb is not None and (over is None or "give_back" in over)
            gb = det.give_back
            give_back = {"seconds": gb.seconds, "window_s": gb.window_s} if gb.enabled and (league_gb or "give_back" in set_here) else None
            drs = (_ManualDrsRule(det.drs.model_dump()) if drs_from_server else det.drs.model_dump()) if det.drs else None
            applied = (server.session or {}) if server else {}
            if applied.get("drs_off"):
                drs = None   # (this session says no DRS: the most specific wins over the server and the league)
            league_flags = rb is not None and (over is None or "flags" in over)
            modes = det.flags.model_dump() if (league_flags or "flags" in set_here) else {k: settings.flag_modes_default for k in FLAG_MODE_KINDS}
        out = {"cut": cut_rule, "give_back": give_back, "drs": drs, "flag_rules": {**{k: getattr(det, k).model_dump() for k in FLAG_RULE_KINDS}, "mandatory_pit": det.mandatory_pit.model_dump() if det.mandatory_pit else None}, "flag_modes": modes, "neutralization": neutral,
               "vsc": det.vsc.model_dump(), "pit": det.pit.model_dump() if det.pit.limit_kmh > 0 else None}
        if not settings.auto_race_control:   # a hosting plan without automatic race control (ACM_AUTO_RACE_CONTROL=false): no automatic flag and no automatic VSC/FCY, whatever a rulebook says
            out["flag_modes"] = {k: "off" for k in FLAG_MODE_KINDS}
            neutral["mode"] = "off"
        if len(_EFFECTIVE) > 64:
            _EFFECTIVE.clear()
        _EFFECTIVE[server_id] = (time.time(), out)
        return out


def _cached(server_id: int, key: str):
    """What `effective_rules` read last (no database, no waiting) or None when it is missing or old (3 x the TTL): the monitor then does NOT show anything live."""
    hit = _EFFECTIVE.get(server_id)
    return hit[1][key] if hit and time.time() - hit[0] < 3 * CUT_RULE_TTL else None


def rules_stale(server_id: int) -> bool:
    """Whether the cached rules of this server are missing or due to be read again (the monitor then reads them in a worker thread)."""
    hit = _EFFECTIVE.get(server_id)
    return not hit or time.time() - hit[0] >= CUT_RULE_TTL


# The one-rule views the callers already use (the live race control asks for each by name):
def cut_rule(server_id: int) -> dict | None: return effective_rules(server_id)["cut"]
def give_back_rule(server_id: int) -> dict | None: return effective_rules(server_id)["give_back"]
def drs_rule(server_id: int) -> dict | None: return effective_rules(server_id)["drs"]
def flag_rules(server_id: int) -> dict: return effective_rules(server_id)["flag_rules"]
def flag_modes(server_id: int) -> dict: return effective_rules(server_id)["flag_modes"]
def neutralization_rule(server_id: int) -> dict: return effective_rules(server_id)["neutralization"]
def flag_rules_cached(server_id: int) -> dict | None: return _cached(server_id, "flag_rules")
def drs_rule_cached(server_id: int) -> dict | None: return _cached(server_id, "drs")
def flag_modes_cached(server_id: int) -> dict | None: return _cached(server_id, "flag_modes")
def neutralization_rule_cached(server_id: int) -> dict | None: return _cached(server_id, "neutralization")
def give_back_rule_cached(server_id: int) -> dict | None: return _cached(server_id, "give_back")
def cut_rule_cached(server_id: int) -> dict | None:
    """With no database and no waiting (the live-only default before the first read): for the places that must not do I/O, as the state snapshot taken under the race-control lock."""
    hit = _EFFECTIVE.get(server_id)
    return hit[1]["cut"] if hit and time.time() - hit[0] < 3 * CUT_RULE_TTL else _ManualCutRule(DEFAULT_CUT_RULE)
flag_rules_stale = drs_rule_stale = flag_modes_stale = neutralization_rule_stale = give_back_rule_stale = cut_rule_stale = rules_stale


def _qualy_grid(sess: Session, c: Championship, server_id: int, filename: str, parsed: dict) -> None:
    """Turn the league's grid suspensions into a grid Penalty on this qualifying result: the places are counted from where each driver
    qualified among the cars that race, and what does not fit (already near the back) stays for the next qualifying."""
    nonrun = set(sess.exec(select(LeagueMember.guid).where(LeagueMember.championship_id == c.id, LeagueMember.non_racing)).all())
    order = [e["driver_guid"] for e in parsed["classification"] if e["driver_guid"] and e["driver_guid"] not in nonrun]
    for x in active_suspensions(sess, c.id, ("grid",), time.time()):
        if filename in x.served or x.guid not in order or x.guid in nonrun:
            continue   # did not qualify in this one: the places wait for the next
        moved = min(x.places_left, len(order) - 1 - order.index(x.guid))
        x.served = [*x.served, filename]
        x.places_left -= moved
        x.active = x.places_left > 0
        if moved:
            sess.add(Penalty(server_id=server_id, filename=filename, driver_guid=x.guid, kind="grid", value=moved, created_by=x.created_by,
                             reason=f"Suspensión de liga: pierde {moved} lugares en la parrilla" + (f" (le quedan {x.places_left} para la siguiente)" if x.places_left else "")))
            discord.staff(f"⛔ **{c.name}**: {x.name or x.guid} pierde {moved} lugares en la parrilla" + (f"; {x.places_left} más en la siguiente carrera" if x.places_left else ""))
        sess.add(x)


def sync_grid_carry(sess: Session, c: Championship, server_id: int | None = None) -> int:
    """A grid Penalty a steward put on a league RACE carries to the next race of the league: it becomes a grid Penalty (auto_key `carry:<id of the original>`) on the qualifying that comes before that next race,
    so the grid of the race is the qualifying's with the places lost (app/gridtimes.py and app/knockoutlive.py read the penalties of the qualifying files). Idempotent: call it as often as you like, the caller commits.
    Which race: the LAST counted race of the league (and the qualifying results counted after it): a race that has another race after it already gave its grid penalties to that one in its own cycle (grid_from_race),
    and a race whose next one has been counted is over for this: the carried penalty stays on the qualifying it went to, nothing moves any more. The places count from where the driver ended up in that grid
    (the grid itself stops the count at the back). A driver who does not run that qualifying keeps nothing: it lapses (unlike a league suspension, which waits). A steward who withdraws the carried penalty
    leaves its row dismissed, so it is not made again; one who deletes the original takes the carried one away (app/penalties.py, also after the next race). Returns how many were made."""
    with league_lock:
        if c.archived_at:
            return 0
        ces = list(sess.exec(select(ChampionshipEvent).where(ChampionshipEvent.championship_id == c.id, ChampionshipEvent.scores == True,   # noqa: E712
                                                              ChampionshipEvent.session_type.in_(("Race", "Qualify"))).order_by(ChampionshipEvent.created_at, ChampionshipEvent.id)))
        races = [i for i, x in enumerate(ces) if x.session_type == "Race"]
        if not races:
            return 0
        race, quals = ces[races[-1]], [x for x in ces[races[-1] + 1:] if x.session_type == "Qualify"]
        src = list(sess.exec(select(Penalty).where(Penalty.server_id == race.server_id, Penalty.filename == race.filename, Penalty.kind == "grid", Penalty.dismissed == False)))   # noqa: E712
        keys = {f"carry:{p.id}" for p in src}
        for x in quals:   # the original is gone (or withdrawn): so is what it carried
            for q in sess.exec(select(Penalty).where(Penalty.server_id == x.server_id, Penalty.filename == x.filename, Penalty.auto_key.like("carry:%"))):
                if q.auto_key not in keys:
                    sess.delete(q)
        if not quals or not src:
            return 0
        nonrun = set(sess.exec(select(LeagueMember.guid).where(LeagueMember.championship_id == c.id, LeagueMember.non_racing)).all())
        made, ran = 0, {}
        for p in src:
            key = f"carry:{p.id}"
            if p.driver_guid in nonrun or sess.exec(select(Penalty.id).where(Penalty.auto_key == key)).first() is not None:
                continue   # a car that does not race has no place to lose; or already carried (a dismissed row counts: a steward took it back)
            for x in quals:   # the first qualifying of the next race the driver ran (a knockout is three files: its grid takes the penalties of all of them, so one is enough)
                if (x.server_id, x.filename) not in ran:
                    try:
                        ran[(x.server_id, x.filename)] = {e["driver_guid"] for e in parse_result_file(Path(settings.data_dir) / "instances" / str(x.server_id) / "results" / x.filename)["classification"]}
                    except (OSError, ValueError, KeyError):
                        log.warning("league %s: the qualifying %s cannot be read: its carried grid penalties wait for the next count", c.id, x.filename)
                        ran[(x.server_id, x.filename)] = None   # not «nobody ran»: unknown, this file is skipped now and the next count tries again
                if p.driver_guid in (ran[(x.server_id, x.filename)] or ()):
                    sess.add(Penalty(server_id=x.server_id, filename=x.filename, driver_guid=p.driver_guid, kind="grid", value=p.value, created_by=p.created_by, auto_key=key,
                                     reason=f"Sanción de la carrera anterior: pierde {p.value} lugares en la parrilla" + (f" ({p.reason})" if p.reason else "")))
                    discord.staff(f"⛔ **{c.name}**: un piloto sancionado en la carrera anterior pierde {p.value} lugares en la parrilla de la siguiente")
                    made += 1
                    break
        sess.flush()
        return made


def _race_served(sess: Session, c: Championship, finished_at: float) -> None:
    """A league race was counted: one less race for every suspension measured in races (the ones put before it ended)."""
    for x in active_suspensions(sess, c.id, ("races", "qualy"), finished_at):
        if x.created_at.replace(tzinfo=timezone.utc).timestamp() <= finished_at:
            x.races_left -= 1
            x.active = x.races_left > 0
            sess.add(x)


def count_results(sess: Session, sc: Schedule, ev: Event, until: float) -> int:
    """Count, for the league of `ev`, the Race and Qualify results its schedule produced: files in the server's results folder written
    between the schedule's start and `until`. Idempotent; returns how many Race results were added. A calendar event is thus a counted
    race of its league (draft or published) without anyone picking files. A Race scores (app/championship.py) and uses up the
    suspensions measured in races; a Qualify result feeds the grid suspensions; practice results are skipped."""
    if not (ev.league_id or ev.count_only_league_id) or not (c := sess.get(Championship, ev.league_id or ev.count_only_league_id)) or c.archived_at:   # an archived league counts no more results
        return 0
    if not league_lock.acquire(blocking=False):   # a league is being archived or edited right now: this runs on the event loop, so it does not wait; the next tick counts (idempotent)
        return 0
    try:
        sess.refresh(c)   # (archived while this waited for the lock?)
        return 0 if c.archived_at else _count_results(sess, sc, ev, c, until)
    finally:
        league_lock.release()


def _count_results(sess: Session, sc: Schedule, ev: Event, c: Championship, until: float) -> int:
    sess.info["race_audit_proposals"] = []
    d, added = Path(settings.data_dir) / "instances" / str(sc.server_id) / "results", 0
    last_end = sc.start_at   # where the race being counted began, for what fell due in it: the end of the one counted before (or the schedule's start)
    for f in sorted(d.glob("*.json")) if d.is_dir() else []:
        if not sc.start_at <= f.stat().st_mtime <= until:
            continue
        if sess.exec(select(ChampionshipEvent).where(ChampionshipEvent.championship_id == c.id, ChampionshipEvent.server_id == sc.server_id,
                                                      ChampionshipEvent.filename == f.name)).first():
            last_end = max(last_end, f.stat().st_mtime)
            continue
        parsed = parse_result_file(f, lambda: join_guids_for(sess, f))
        if parsed["type"] not in ("Race", "Qualify"):
            continue
        scores = ev.league_id is not None   # a practice (count_only_league_id) is listed but adds nothing: no points, no suspension served, no grid, no cut warnings
        sess.add(ChampionshipEvent(championship_id=c.id, server_id=sc.server_id, filename=f.name, event_id=ev.id, session_type=parsed["type"], scores=scores,
                                   rulebook_snapshot=counted_rules(sess, sc.server_id, c, ev, sc).model_dump(mode="json")))
        sess.flush()  # sanctions read this row in the same transaction
        if not scores:
            continue
        if parsed["type"] == "Race":
            added += 1
            _race_served(sess, c, f.stat().st_mtime)
            cut_notices(sess, c, sc.server_id, f.name, parsed)
            cut_penalties(sess, c, sc.server_id, f.name, parsed, f.stat().st_mtime, last_end)
            drs_penalties(sess, c, sc.server_id, f.name, parsed, f.stat().st_mtime, last_end)
            flag_penalties(sess, c, sc.server_id, f.name, parsed, f.stat().st_mtime, last_end)
            give_back_penalties(sess, c, sc.server_id, f.name, parsed, f.stat().st_mtime, last_end)
            neutral_penalties(sess, c, sc.server_id, f.name, parsed, f.stat().st_mtime, last_end)
            live_penalties(sess, c, sc.server_id, f.name, parsed, f.stat().st_mtime, last_end)
            last_end = f.stat().st_mtime
        else:
            _qualy_grid(sess, c, sc.server_id, f.name, parsed)
    sync_grid_carry(sess, c)   # at every count, not only when a qualifying is new: a file that could not be read, or a penalty put since, is brought up to date
    sess.commit()
    for server_id, kind, fields in sess.info.pop("race_audit_proposals", []):
        record(server_id, kind, **fields, executed=True, persistence="committed")
    return added


# --- suspensions ---

susp_router = APIRouter(prefix="/championships/{championship_id}/suspensions", tags=["leagues"])


class SuspensionIn(BaseModel):
    guid: str = Field(pattern=r"^\d{17}$")
    kind: Literal["ban", "time", "races", "qualy", "grid"]
    days: int | None = Field(default=None, ge=1, le=365)  # time
    races: int | None = Field(default=None, ge=1, le=50)  # races, qualy
    places: int | None = Field(default=None, ge=1, le=100)  # grid
    reason: str = Field(min_length=3, max_length=300)

    @model_validator(mode="after")
    def _has_its_amount(self) -> SuspensionIn:
        need = {"time": self.days, "races": self.races, "qualy": self.races, "grid": self.places}
        if self.kind in need and need[self.kind] is None:
            raise ValueError({"time": "days", "races": "races", "qualy": "races", "grid": "places"}[self.kind] + " is required for this kind")
        return self


def _describe(x: LeagueSuspension) -> str:
    return {"ban": "baneo de la liga", "time": f"suspendido hasta <t:{int(x.until or 0)}:F>", "races": f"suspendido {x.races_left} carrera(s)",
            "qualy": f"sin clasificar {x.races_left} carrera(s)", "grid": f"pierde {x.places_left} lugares en la parrilla"}[x.kind]


@susp_router.get("")
def list_suspensions(championship_id: int, sess: SessionDep) -> list[dict]:
    """Active ones first, then the 20 most recent finished."""
    _league(sess, championship_id)
    rows = sess.exec(select(LeagueSuspension).where(LeagueSuspension.championship_id == championship_id).order_by(LeagueSuspension.id.desc())).all()
    now = time.time()
    live = [x for x in rows if x.active and not (x.kind == "time" and (x.until or 0) <= now)]
    old = [x for x in rows if x not in live][:20]
    return [{"id": x.id, "guid": x.guid, "name": x.name, "kind": x.kind, "detail": _describe(x), "until": x.until, "races_left": x.races_left,
             "places_left": x.places_left, "reason": x.reason, "created_by": x.created_by, "active": x in live} for x in live + old]


@susp_router.post("", status_code=201)
@serialized
def add_suspension(championship_id: int, body: SuspensionIn, sess: SessionDep, user: CurrentUser) -> dict:
    c = _league(sess, championship_id, writing=True)
    m = sess.get(LeagueMember, (championship_id, body.guid))
    if not m:
        raise HTTPException(404, "driver not on the roster")
    if m.non_racing:
        raise HTTPException(422, "a car that does not race cannot be suspended")
    x = LeagueSuspension(championship_id=championship_id, guid=body.guid, name=m.name, kind=body.kind, reason=body.reason.strip(), created_by=user.username,
                         until=time.time() + body.days * 86400 if body.kind == "time" else None,
                         races_left=body.races or 0 if body.kind in ("races", "qualy") else 0, places_left=body.places or 0 if body.kind == "grid" else 0)
    sess.add(x)
    sess.commit()
    sess.refresh(x)
    discord.staff(f"⛔ **{c.name}**: {m.name or m.guid} — {_describe(x)}. Motivo: {x.reason}")
    return {"id": x.id, "detail": _describe(x)}


@susp_router.delete("/{suspension_id}", status_code=204)
@serialized
def lift_suspension(championship_id: int, suspension_id: int, sess: SessionDep) -> None:
    _league(sess, championship_id, writing=True)
    x = sess.get(LeagueSuspension, suspension_id)
    if not x or x.championship_id != championship_id:
        raise HTTPException(404, "suspension not found")
    x.active = False
    sess.add(x)
    sess.commit()
