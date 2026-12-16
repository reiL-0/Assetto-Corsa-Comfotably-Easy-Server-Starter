"""The small slice of AC Server Manager (ACSM) that the league site reads, served from this manager's own state.

Point a site's `acsmUrl` at `<manager>/api/v1/servers/<id>/acsm` and its live timing, track map and telemetry
validation work with no ACSM or stracker. All routes are public reads (the manager listens on localhost only).
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from app import csp, endurance, practicekeep, records, supervisor
from app.live import racecontrol
from app.live.board import LiveBoard
from app.content import _read_json, _tracks_dir

router = APIRouter(prefix="/servers/{server_id}/acsm", tags=["acsm-compat"])

_NAME = re.compile(r"^(?!.*\.\.)\w[\w .\-]*(?<! )\Z")  # one folder name: no separators, no "..", nothing hidden; spaces allowed (AC layouts: «full course»)


@router.get("/api/live-timings/leaderboard.json")
def leaderboard(server_id: int) -> dict:
    inst = supervisor.get(server_id)
    if not inst or not inst.running:
        raise HTTPException(409, "server not running")  # 4xx, not 5xx: a stopped server is normal and must not count as a manager error; sites treat a failed fetch as "offline"
    if inst.acsp:
        board = inst.acsp.board
        lb = racecontrol.annotate_pits(server_id, board.session, board.leaderboard())
        if inst.director:   # (ours: the simulated clock of the running weather plan, for the live pages and the external API)
            lb["TimeOfDay"], lb["TimeMultiplier"] = inst.director.clock_hhmm(), inst.director.mult
        return _with_classes(server_id, endurance.annotate(lb, board.drivers, board.shared, time.time()))
    out = inst.logboard.board.leaderboard()   # no plugin socket (yet): the same table read from acServer's log
    info = _read_json(inst.cwd / "info.json")
    track, _, config = csp.clean_track(str(info.get("track", ""))).partition("-")
    out.update(ServerName=info.get("name", ""), Track=track, TrackConfig=config)
    return _with_classes(server_id, out)


def _with_classes(server_id: int, lb: dict) -> dict:
    """The class of each car, its place in the class and its team (app/classes.py), from the applied session and entry list."""
    from sqlmodel import Session

    from app import classes
    from app.db import engine
    from app.models import Server
    with Session(engine) as s:
        srv = s.get(Server, server_id)
        classes.decorate(lb, endurance.active(srv.session).get("classes"), srv.entry_list) if srv else None
    return lb


@router.get("/api/live-timings/kept.json")
def kept(server_id: int) -> dict:
    """The drivers of the practice kept across an idle stop (app/practicekeep.py), as the site's board lists drivers who left. For a stopped
    (hibernating) server, whose leaderboard.json is a 409 and so shows nobody: the session did not change, only the server went to sleep."""
    row = practicekeep.load(server_id)
    board = LiveBoard()
    if row:
        practicekeep.seed(board, row.drivers)
    return {"DisconnectedDrivers": board.leaderboard()["DisconnectedDrivers"]}


@router.get("/api/live-timings/records.json")
def track_records(server_id: int) -> dict:
    """The best valid laps kept for the track this server is set up with: top 10 of each car. Works for a stopped server: it reads the set-up, not the running instance."""
    from sqlmodel import Session

    from app.db import engine
    from app.models import Server
    with Session(engine) as s:
        srv = s.get(Server, server_id)
    if not srv:
        raise HTTPException(404, "not found")
    conf = (srv.config or {}).get("SERVER", {})
    track, config = csp.clean_track(str(conf.get("TRACK", ""))), str(conf.get("CONFIG_TRACK", "") or "")
    return {"Track": track, "TrackConfig": config, "Cars": records.top(track, config)}


@router.get("/api/live-timings/track-shape.json")
def track_shape(server_id: int) -> dict:
    """The line and the corners (T1..Tn) of the layout this server is set up with, learnt from the quickest clean lap driven on it
    (app/live/trackshape.py), with the start/finish line (`start`: x, z and the direction of travel) and the pit lane (`pit`: points) when
    the track came with its AI lines. 404 until there is any of it. Works for a stopped server, like records.json."""
    from sqlmodel import Session

    from app.db import engine
    from app.live import trackshape
    from app.models import Server
    with Session(engine) as s:
        srv = s.get(Server, server_id)
    if not srv:
        raise HTTPException(404, "not found")
    conf = (srv.config or {}).get("SERVER", {})
    track, config = str(conf.get("TRACK", "")), str(conf.get("CONFIG_TRACK", "") or "")
    shape, marks = trackshape.get(track, config), trackshape.landmarks(track, config)
    if not shape and not marks:
        raise HTTPException(404, "no shape yet")
    out = dict(shape or {"track": csp.clean_track(track), "config": config, "lapMs": 0, "points": [], "corners": []})
    marks = dict(marks)   # (a copy: the dict is the cache of landmarks())
    line = marks.pop("line", None)
    out.update(marks)   # start/finish line and pit lane, from the AI lines (when the track came with them)
    if not out["points"] and line:   # nobody has lapped it yet: the track's own racing line draws it, and gives its corners
        out["points"], out["corners"], out["source"] = line, trackshape.find_corners([tuple(p) for p in line]), "ai"
    out["corners"] = trackshape.name_corners(out["corners"], trackshape.sections(track, config))   # «Tamburello» for T2, from the track's sections.ini
    if "start" not in out and len(out["points"]) > 1:   # no AI lines: the traced lap starts at the line too
        (x0, z0), (x1, z1) = out["points"][0], out["points"][1]
        out["start"] = [x0, z0, round(x1 - x0, 2), round(z1 - z0, 2)]
    return out


def _asset(track: str, config: str, rel: str) -> Path:
    if not _NAME.match(track) or (config and not _NAME.match(config)):
        raise HTTPException(404, "not found")
    base = _tracks_dir() / track
    p = base / config / rel if config else base / rel
    if not p.is_file():
        raise HTTPException(404, "not found")
    return p


@router.get("/content/tracks/{track}/map.png")
@router.get("/content/tracks/{track}/{config}/map.png")
def map_png(track: str, config: str = "") -> FileResponse:
    from app import kn5map   # (a map drawn from the track's .kn5 at upload, when the pack had none or a placeholder: it comes first)
    return FileResponse(kn5map.generated(track, config, "map.png") or _asset(track, config, "map.png"), media_type="image/png")


@router.get("/content/tracks/{track}/data/map.ini")
@router.get("/content/tracks/{track}/{config}/data/map.ini")
def map_ini(track: str, config: str = "") -> FileResponse:
    from app import kn5map
    return FileResponse(kn5map.generated(track, config, "map.ini") or _asset(track, config, "data/map.ini"), media_type="text/plain")
