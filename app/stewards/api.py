"""Incident list, the on/off switch of the automatic stewards and the intake of track-limit reports from the drivers' own game (steward reads,
admin writes: the router guard in api/v1)."""

import asyncio
import time
from collections import deque
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlmodel import select

from app import supervisor
from app.auth import require_any
from app.db import SessionDep
from app.models import Incident
from app.stewards import limits_config, limits_filter
from app.stewards.limits_filter import TrackLimitsConfig
from app.servers import ServerOut, _get, _out
from app.stewards import engine

router = APIRouter(prefix="/servers/{server_id}", tags=["stewards"])
# The website files the drivers' reports with a token that may do THIS and nothing else (role `reporter`, the lowest; stewards and admins pass too, a plain driver does not). It is its own router because
# the one above is included with the steward guard, whose writes need admin: a leaked website token must not be able to start, kick or read configs.
report_router = APIRouter(prefix="/servers/{server_id}", tags=["stewards"], dependencies=[Depends(require_any("reporter", "steward", "admin"))])


REPORTS_KEPT = 300   # track-limit reports kept per server for the stewards to read (memory only, the race audit keeps the same in order): about three races of cuts
_recent: dict[int, deque] = {}   # server id -> {t, session_type, car_id, name, guid, decision, report}; `decision` is "counted" or the filter that dropped it


def _remember(server_id: int, car_id: int, name: str, guid: str | None, session_type, decision: str, report: dict) -> None:
    _recent.setdefault(server_id, deque(maxlen=REPORTS_KEPT)).append(
        {"t": time.time(), "session_type": session_type, "car_id": car_id, "name": name, "guid": guid, "decision": decision, "report": report})


class StewardsIn(BaseModel):
    mode: Literal["off", "shadow"]


@router.get("/incidents", response_model=list[Incident])
def list_incidents(server_id: int, sess: SessionDep, kind: str | None = None, limit: int = 100, current: bool = False) -> list[Incident]:
    """`current`: only what happened since the session that is running began (a restart or a new session starts again, nothing before it); a stopped server has none."""
    q = select(Incident).where(Incident.server_id == server_id).order_by(Incident.ts.desc()).limit(min(limit, 500))
    if kind:
        q = q.where(Incident.kind == kind)
    if current:
        inst = supervisor.get(server_id)
        if not inst or not inst.running or not inst.acsp:
            return []
        now = time.time()
        q = q.where(Incident.ts >= now - inst.acsp.board.elapsed_ms(now) / 1000 - 3)   # (3 s: the clock of the session and the stamp of an incident are read apart)
    return list(sess.exec(q).all())


@router.put("/stewards", response_model=ServerOut)
def set_stewards(server_id: int, body: StewardsIn, sess: SessionDep) -> ServerOut:
    """off: the engine ignores the server. shadow: it records incidents and does nothing else."""
    s = _get(sess, server_id)
    s.stewards = body.mode
    sess.add(s)
    sess.commit()
    sess.refresh(s)
    return _out(s)


@router.get("/track-limits", response_model=TrackLimitsConfig, dependencies=[Depends(require_any("admin"))])
def get_track_limits(server_id: int, sess: SessionDep) -> TrackLimitsConfig:
    _get(sess, server_id)
    return limits_config.load(server_id)


@router.get("/track-limits/reports")
def recent_limit_reports(server_id: int, sess: SessionDep, guid: str | None = None, decision: str | None = None, all_sessions: bool = False, limit: int = Query(default=200, ge=1, le=REPORTS_KEPT)) -> dict:
    """What the drivers' games reported as off-track excursions and what the manager decided with each one ("counted", or the filter that dropped it: min_speed, max_cut_s, min_slow_ratio,
    post_cut_slowdown, between_s, wheels_out, during_caution): for a steward to review the filtered ones by hand and to calibrate the thresholds (speeds in km/h, `ms` the time outside).
    With the server running: the current session, unless `all_sessions`. Stopped (after the race the server may have idled out): the last reports kept, which is when they are read. `summary` is per driver."""
    _get(sess, server_id)
    inst = next((i for i in supervisor.live() if i.server_id == server_id), None)
    since = 0.0 if all_sessions or inst is None or inst.acsp is None else inst.acsp.session_started   # (the session's beginning, not its green flag: a race waits first, and a restart waits again)
    copy = list(_recent.get(server_id, ()))   # (one C-level copy: the event loop appends to the deque while this runs in a worker thread, and iterating it from Python code could raise "deque mutated")
    rows = [r for r in copy if r["t"] >= since and (guid is None or r["guid"] == guid) and (decision is None or r["decision"] == decision)]
    per: dict[str, dict] = {}
    for r in rows:
        d = per.setdefault(r["guid"] or r["name"], {"guid": r["guid"], "name": r["name"], "counted": 0, "filtered": {}})
        if r["decision"] == "counted":
            d["counted"] += 1
        else:
            d["filtered"][r["decision"]] = d["filtered"].get(r["decision"], 0) + 1
    return {"summary": sorted(per.values(), key=lambda d: (-sum(d["filtered"].values()), -d["counted"])), "reports": rows[-limit:]}


@router.put("/track-limits", response_model=TrackLimitsConfig, dependencies=[Depends(require_any("admin"))])
def put_track_limits(server_id: int, body: TrackLimitsConfig, sess: SessionDep) -> TrackLimitsConfig:
    _get(sess, server_id)
    limits_config.save(sess, server_id, body)
    return body


class LimitsIn(BaseModel):
    """What a driver's CSP script (static/csp/opr_cuts.lua on the website) saw: it was off the track for `ms`."""

    car_id: int = Field(ge=0, le=255)  # its server slot (ac.getCar(0).sessionID) == the ACSP car_id
    name: str = Field(max_length=80)  # the driver's name, to check the slot is theirs
    ms: int = Field(ge=0, le=600_000)  # time spent outside
    wheels: int = Field(ge=0, le=4)  # most wheels outside during it
    speed: float = Field(ge=0, le=1000)  # top speed outside, km/h
    vo: float | None = Field(default=None, ge=0, le=1000, allow_inf_nan=False)
    vi: float | None = Field(default=None, ge=0, le=1000, allow_inf_nan=False)
    vp: float | None = Field(default=None, ge=0, le=1000, allow_inf_nan=False)
    lap: int = Field(default=0, ge=0, le=10_000)
    spline: float = Field(default=0.0, ge=0, le=1)  # track position where it started
    pos: list[float] = Field(default_factory=list, max_length=3)  # world x, y, z where it started


@report_router.post("/stewards/report", status_code=204)
async def report_limits(server_id: int, body: LimitsIn, sess: SessionDep) -> None:
    """Track-limit evidence from the driver's own game (sent through the website, which checks nothing but the shape: this route does the rest).
    204 queued or ignored on purpose (mode off, flood) · 409 the server is not running or that slot is not that driver.
    `async` so the live state (cars, session) is read on the event loop, where ACSPClient changes it; the database lookup goes to a thread."""
    await asyncio.to_thread(_get, sess, server_id)
    cfg = await asyncio.to_thread(limits_config.load, server_id)
    inst = next((i for i in supervisor.live() if i.server_id == server_id), None)
    if not inst or not inst.acsp:
        raise HTTPException(409, "server not running")
    cars = inst.acsp.cars
    car = cars.get(body.car_id)
    if not car or (car.get("driver_name") or "").strip().lower() != body.name.strip().lower():
        raise HTTPException(409, "that car is not that driver")
    if engine.record_limits(inst.acsp, body.car_id, body.name, body.model_dump(exclude={"car_id", "name"})):
        from app.live.racecontrol import on_cuts, state_of, _lock
        rc = state_of(server_id, True, inst.acsp.session, create=True)
        with _lock:
            now = time.monotonic()
            ok, reason = limits_filter.count_cut(cfg, body.model_dump(), now, rc.flag,
                                                rc._limits_counted.get(body.car_id))
            report = body.model_dump(exclude={"car_id", "name", "pos"})   # what the driver's game saw (the world position is left out): with the decision it is what a steward needs to say afterwards whether a filter was too strict or too lax
            _remember(server_id, body.car_id, body.name, car.get("driver_guid"), (inst.acsp.session or {}).get("session_type"),
                      "counted" if ok else reason, report)   # (the pace car never gets here: record_limits refuses it)
            if ok and body.car_id != rc.pace_car:
                on_cuts(server_id, inst.acsp.session, body.car_id, 1, True)
                rc._limits_counted[body.car_id] = now
                rc.audit("cut_counted", car=body.car_id, report=report, executed=True)
            elif not ok:
                rc.audit("cut_filtered", car=body.car_id, reason=reason, report=report, executed=False)
        from app.live.racecontrol import on_excursion
        on_excursion(server_id, inst.acsp.session, body.car_id, body.ms, body.lap, body.spline)   # (the advantage judge: when the excursion started and how long it lasted)
