"""Lifecycle of a managed server as the domain sees it: apply a session, start, stop. No HTTP in here.

`app/servers.py` (the routes), `app/schedule.py` (the scheduler, the wake) and `app/events.py` (run an event) all call these; the routes
translate `ServerError` into an `HTTPException` with the same status and detail they always had.

Locking: ONE per-server lock (`server_lock`) makes the composite operations atomic (apply = stop + start, a start with its INI files,
a stop). `supervisor` has its own lock inside start/stop; the order is always server_lock -> supervisor, so there is no deadlock.
Callers that already hold the lock (the scheduler deciding `loaded` and applying as one step) pass `held=True`; the lock is not reentrant.

The database session is the caller's (`sess`): the service commits what it changes and never opens one.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import time
from dataclasses import dataclass
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path

from fastapi import HTTPException
from sqlmodel import Session, select

from app import carfamilies, content, csp, endurance, integrity, pitentry, practicekeep, supervisor, timeline
from app.live import racecontrol as live_rc
from app.config import settings
from app.models import Server
from app.schemas.servers import OptionsIn, SessionIn
from app.services import ini_generator

log = logging.getLogger("acmanager.server_service")


class ServerError(Exception):
    """A refusal the caller should show: `status` is the HTTP-equivalent code, `detail` the message (the routes pass both through)."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


@dataclass
class ApplyResult:
    """What `apply` did. A refusal BEFORE anything is saved (bad session, content missing) is a raised ServerError; once the configuration is
    committed the outcome is this: `restarted` (it was (re)started with the new config) or `start_error` (config saved, start failed: the
    server keeps the new config and a later start / retry uses it)."""

    restarted: bool = False
    start_error: ServerError | None = None



def pace_guid_of(session: dict | None) -> str | None:
    """The SteamID of the pace car a session names, by `pace_source`: the driver (real, also for a session that does not say), the bot of the manager (bot; None while no bot SteamID is configured), nobody (off)."""
    session = session or {}
    source = session.get("pace_source") or "real"
    if source == "off":
        return None
    return (settings.pace_bot_steam_id or None) if source == "bot" else session.get("pace_steam_id")


def pace_changed(new_id: str | None, new_kmh: int | None, old_id: str | None, old_kmh: int | None) -> bool:
    """Does applying a session name the pace car again? When the Steam ID changes, or when the session gives a speed it did not have: an old preset or event that says nothing of the speed (None) must not bring
    back the pace car the director replaced in the live panel, and clearing the speed takes effect at the next start (nothing live to undo)."""
    return new_id != old_id or (new_kmh is not None and new_kmh != old_kmh)

def book_pace_slot(entry_list: list[dict], guid: str, model: str, cap: int) -> list[dict] | None:
    """The entry list with a slot for the pace car's Steam ID (bot or driver): without one it cannot join a full or locked list. An EXTRA slot at the end, so no driver loses a place
    (and no slot changes its index), of `model` when the session has it, else of its most common car; with no room (`cap`) a free slot, one of `model` first.
    As it was when nobody is named or he is already in the list; None when there is neither room nor a free slot."""
    if not guid or not entry_list or any(guid in str(e.get("GUID") or "").split(";") for e in entry_list):
        return entry_list
    mine = {"GUID": guid, "DRIVERNAME": "Pace Car", "TEAM": "", "BALLAST": 0, "RESTRICTOR": 0}
    if len(entry_list) < cap:
        models = [e["MODEL"] for e in entry_list]
        car = model if model in models else max(models, key=models.count)
        return [*entry_list, {"MODEL": car, "SKIN": next(e.get("SKIN", "") for e in entry_list if e["MODEL"] == car), "SPECTATOR_MODE": 0, **mine}]
    free = [i for i, e in enumerate(entry_list) if not e.get("GUID") and not e.get("TEAM")]
    if not free:
        return None
    i = next((i for i in free if entry_list[i]["MODEL"] == model), free[-1])
    return [*entry_list[:i], {**entry_list[i], **mine}, *entry_list[i + 1:]]


def ports(base: int) -> dict[str, int]:
    return ini_generator.ports(base, settings.port_range_start, settings.port_range_end)


def _load(sess: Session, server_id: int) -> Server:
    s = sess.get(Server, server_id)
    if not s:
        raise ServerError(404, "server not found")
    return s


DEFAULT_WEATHER = {"GRAPHICS": "3_clear", "BASE_TEMPERATURE_AMBIENT": 18, "BASE_TEMPERATURE_ROAD": 6,
                   "VARIATION_AMBIENT": 1, "VARIATION_ROAD": 1}


# One lock per server for the COMPOSITE operations (apply = stop + start, start with its INI files, stop). supervisor has its own per-server
# lock inside start/stop; the order is always servers -> supervisor, so there is no deadlock (nothing in supervisor takes this one).
# ponytail: in-process (asyncio), like the supervisor registry: one manager process; a second process would need a file/DB lock.
server_locks: dict[int, asyncio.Lock] = {}


def server_lock(server_id: int) -> asyncio.Lock:
    return server_locks.setdefault(server_id, asyncio.Lock())


def check_content(body: SessionIn, wanted: list[str]) -> dict[str, list[str]]:
    """Track, layout and cars must be installed and loadable by acServer. Returns each car's skins."""
    tracks = {t["track"]: t for t in content.list_tracks()}
    t = tracks.get(body.track)
    if not t or not t["usable"]:
        raise ServerError(400, f"track {body.track!r} is not installed")
    layouts = [c["config"] for c in t["configs"] if c["config"]]
    if body.track_config and body.track_config not in layouts:
        raise ServerError(400, f"layout {body.track_config!r} is not installed for {body.track}")
    if layouts and not body.track_config and not (content._tracks_dir() / body.track / "data" / "surfaces.ini").is_file():
        raise ServerError(400, f"{body.track} needs a layout: {', '.join(layouts)}")
    cars = {c["car"]: c for c in content.list_cars() if c["usable"]}
    missing = [c for c in wanted if c not in cars]
    if missing:
        raise ServerError(400, f"cars not installed: {', '.join(missing)}")
    return {c: cars[c]["skins"] for c in wanted}


def check_pace_lines(body: SessionIn, held: bool) -> SessionIn:
    """The pace bot drives on the track's AI lines (kept when the track is uploaded): a session that names it on a layout that has none is refused, and the admin is told to install the track again.
    `held` = a scheduled event loading itself (nobody there to answer): it must not fail to start for this, so it goes without a pace car (`off`) and says so in the log."""
    if body.pace_source != "bot" or pitentry.bot_ready(body.track, body.track_config):
        return body
    if held:
        log.warning("pace bot: %s/%s has no AI lines or pit boxes kept; the scheduled session starts without a pace car", body.track, body.track_config or "-")
        return body.model_copy(update={"pace_source": "off"})
    raise ServerError(409, no_lines_detail(body.track, body.track_config))


def no_lines_detail(track: str, config: str = "") -> str:
    return (f"the pace bot cannot be used on {track}{'/' + config if config else ''}: upload the track again "
            "(with its ai/ folder and its .kn5 files) so its AI lines and pit boxes are kept")


def _skin_for(skins: dict[str, list[str]], car: str, rand: bool) -> str:
    """The skin of a slot nobody chose: the pack's first, or a random one of the car's when the session asks for it."""
    pool = skins[car] or [""]
    return random.choice(pool) if rand else pool[0]


# acServer v1.15 passes a vote when votes > trunc(connected × quorum) (kick: connected - 1); read from the binary (main.GetQuorumForCurrentVote / StepVote),
# it keeps the quorum as a float with no clamp. 200 % can never be reached, and the shortest duration closes the failed vote at once (0 would mean 10 s).
BLOCK_VOTES = {"KICK_QUORUM": 200, "VOTING_QUORUM": 200, "VOTE_DURATION": 1}
# NOT acServer's default: without these keys it reads 0 % (measured), and then one vote passes. These are the values of AC's own server_cfg template, written back when the block is lifted.
VOTES_OPEN = {"KICK_QUORUM": 85, "VOTING_QUORUM": 80, "VOTE_DURATION": 20}


def votes_blocked(srv: dict) -> bool:
    return all(str(srv.get(k)) == str(v) for k, v in BLOCK_VOTES.items())   # str: an uploaded server_cfg.ini keeps every value as text


def with_vote_block(config: dict, session: dict | None) -> dict:
    """The config acServer gets: votes blocked on EVERY server (owner, 2026-12-16: one vote restarted a finished race and its result was lost) unless the admin unticked the option for this session."""
    if ((session or {}).get("options") or {}).get("block_votes") is False:
        return config
    return {**config, "SERVER": {**(config.get("SERVER") or {}), **BLOCK_VOTES}}


def default_pace(body: SessionIn) -> SessionIn:
    """A session that names no pace car (the default: "real" with no driver; an event or a preset that says nothing) gets the bot wherever the bot can drive. "off" is a choice and stays."""
    if body.pace_source == "real" and not body.pace_steam_id and settings.pace_bot_steam_id and pitentry.bot_ready(body.track, body.track_config):
        return body.model_copy(update={"pace_source": "bot"})
    return body


def _apply_options(cfg: dict, srv: dict, o: OptionsIn) -> None:
    """Write every option the form sent; leave the rest of the file alone."""
    was_blocked = votes_blocked(srv)   # before the loop below: a vote field sent in the same request would hide the block
    for field, value in o.model_dump(exclude={"weather", "dynamic_track", "block_votes"}, exclude_none=True).items():
        srv[field.upper()] = int(value) if isinstance(value, bool) else value
    if o.block_votes:
        srv.update(BLOCK_VOTES)
    elif o.block_votes is False and was_blocked:   # only undo OUR values: a hand-set quorum stays, and so does a field sent with this request
        srv.update({k: v for k, v in VOTES_OPEN.items() if getattr(o, k.lower()) is None})
    if o.weather is not None:
        for name in [k for k in cfg if k.startswith("WEATHER_")]:
            del cfg[name]
        for i, w in enumerate(o.weather):
            cfg[f"WEATHER_{i}"] = {
                "GRAPHICS": w.graphics, "BASE_TEMPERATURE_AMBIENT": w.ambient, "BASE_TEMPERATURE_ROAD": w.road,
                "VARIATION_AMBIENT": w.ambient_var, "VARIATION_ROAD": w.road_var,
                "WIND_BASE_SPEED_MIN": w.wind_min, "WIND_BASE_SPEED_MAX": max(w.wind_min, w.wind_max),
                "WIND_BASE_DIRECTION": w.wind_direction, "WIND_VARIATION_DIRECTION": w.wind_direction_var,
            }
    if o.dynamic_track is not None:
        cfg["DYNAMIC_TRACK"] = {k.upper(): v for k, v in o.dynamic_track.model_dump().items()}


def _clock_key(cfg: dict) -> tuple:
    """What defines the session clock (app/timeline.py): changing any of it restarts the clock; a typo fix in the name does not."""
    g = lambda sec, k: (cfg.get(sec) or {}).get(k)  # noqa: E731
    return (g("PRACTICE", "TIME"), g("QUALIFY", "TIME"), g("RACE", "LAPS"), g("RACE", "TIME"), g("SERVER", "TRACK"),
            g("SERVER", "CONFIG_TRACK"), g("SERVER", "LOOP_MODE"))


async def start_unlocked(server_id: int, sess: Session) -> dict:
    s = _load(sess, server_id)
    if not settings.acserver_cmd:
        raise ServerError(400, "ACM_ACSERVER_CMD is not configured")
    try:
        integrity.gate(sess, s)   # 409 in «require» mode when the content differs from its seal
    except HTTPException as e:   # ponytail: gate still raises the HTTP type (it is also a route helper of app/integrity.py); translated here, once
        raise ServerError(e.status_code, str(e.detail)) from e
    from app import knockoutlive
    knockoutlive.clear(server_id)   # a new start: a knockout cycle of the old one is over
    planned, planned_at = timeline.server_position(s), time.time()   # where the session clock is, read before acServer re-anchors it
    p = ports(s.base_port)
    try:
        inst = await supervisor.start(
            server_id,
            write_instance(s),
            acsp_remote_port=p["plugin"],
            acsp_local_port=p["plugin_local"],
            http_port=p["http_internal"],
            cpu_percent=s.cpu_limit,
            mem_mb=s.mem_limit_mb,
            nascar_config=(s.session or {}).get("nascar"),
            rolling=live_rc.formation_style(server_id, s.session),
            cuts_off=tuple((s.session or {}).get("cuts_off") or ()),
        )
    except RuntimeError as e:
        raise ServerError(409, str(e)) from e
    inst.pace_steam_id = pace_guid_of(s.session)
    inst.pace_kmh = (s.session or {}).get("pace_kmh")
    inst.set_weather_plan(s.weather_plan, s.config)
    if old := _boots.pop(server_id, None):
        old.cancel()   # a start of a start that has not finished: the new instance is the one that counts
    if sequence := timeline.sequence_of(s):   # more than three sessions: grow acServer's list first, then move the clock (both before anybody can join)
        kinds = [t for name, t in timeline.TYPES if s.config.get(name)]
        _boots[server_id] = asyncio.create_task(_boot(server_id, inst, sequence, kinds, planned, planned_at))
    else:
        timeline.start_resume(server_id, planned, planned_at)   # if the session clock ran while the server was off, move it to where the clock is
    return {"running": inst.running, "pid": inst.pid}


_boots: dict[int, asyncio.Task] = {}   # server id -> its start-up task (a reference, so it is not collected; the next start cancels it)


async def _boot(server_id: int, inst, sequence: list[dict], kinds: list[int], planned: dict | None, planned_at: float) -> None:
    from app import sessionpatch   # late: it needs ptrace and ctypes only where a sequence is used
    if await sessionpatch.install(server_id, sequence, kinds, inst) is not None or supervisor.get(server_id) is not inst:
        return   # not installed (it said why): the server plays its own three sessions, and the clock must not move it by the indexes of a sequence it does not have
    await timeline.resume(server_id, planned, planned_at)


async def stop_instance(server_id: int, inst: supervisor.Instance, reason: str) -> None:
    """Automatic stops (end of an event): same exclusion as the others, and only if `inst` is still the registered one (an apply may have replaced it)."""
    async with server_lock(server_id):
        was = getattr(inst, "nascar_config", None)
        if await supervisor.stop(server_id, reason=reason, only=inst):   # (False: an apply replaced the instance meanwhile; the new session keeps what it has)
            supervisor.notify_stopped(server_id, was)


def check_slots(config: dict, entry_list: list) -> None:
    """The plan's slot cap (ACM_MAX_SLOTS) on whatever is about to be saved or started: every route that can change MAX_CLIENTS or the entry list, and the start itself, come through here."""
    try:
        n = int((config.get("SERVER") or {}).get("MAX_CLIENTS") or 0)
    except (TypeError, ValueError):
        n = 0
    n = max(n, len(entry_list))
    if n > settings.max_slots:
        raise ServerError(400, f"this plan allows {settings.max_slots} slots per server at most (asked for {n})")
    srv = config.get("SERVER") or {}
    check_pitboxes(str(srv.get("TRACK") or ""), str(srv.get("CONFIG_TRACK") or ""), n)


def check_pitboxes(track: str, config: str, slots: int) -> None:
    """A track layout holds as many cars as it has pit boxes (its ui_track.json says; a track that does not say has no cap)."""
    boxes = content.pitboxes(track, config)
    if boxes and slots > boxes:
        raise ServerError(400, f"this track has {boxes} pit boxes: {slots} slots do not fit")


def write_instance(s: Server) -> Path:
    check_slots(s.config, s.entry_list)
    d = Path(settings.data_dir) / "instances" / str(s.id)
    (d / "cfg").mkdir(parents=True, exist_ok=True)
    (d / "results").mkdir(exist_ok=True)
    supervisor.protect_instance(d)
    # acServer reads content/ and system/ relative to its cwd: share the install's copies.
    bin_dir = settings.acserver_dir()
    if bin_dir:
        content.setups_dir()   # exists before it is linked
    for name in ("content", "system", "setups"):
        link = d / name
        if bin_dir and not link.exists() and (bin_dir / name).is_dir():
            link.symlink_to(bin_dir / name)
    (d / "cfg" / "server_cfg.ini").write_text(ini_generator.server_cfg(practicekeep.with_grip(with_vote_block(s.config, s.session), (kept.grip if (kept := practicekeep.load(s.id)) else None)), ports(s.base_port), bool(s.welcome or csp.extra_for(s.id, s.csp_extra, s.csp_off, s.session).strip()), csp.hub_enabled(s.csp_off), csp.min_build_for(s.csp_off), s.entry_list, csp.start_locked(s.csp_off)))
    (d / "cfg" / "entry_list.ini").write_text(ini_generator.entry_list(s.entry_list))
    welcome = d / "cfg" / "welcome.txt"
    extra = csp.extra_for(s.id, s.csp_extra, s.csp_off, s.session)
    if s.welcome or extra.strip():
        welcome.write_text(csp.welcome_with_extra(s.welcome, extra))
    else:
        welcome.unlink(missing_ok=True)
    return d


async def apply(sess: Session, s: Server, body: SessionIn, held: bool = False) -> ApplyResult:
    """`held`: the caller already holds server_lock(s.id) (schedule does, to decide on `loaded` and apply as one step); the lock is not reentrant."""
    server_id = s.id
    try:
        body = carfamilies.resolve(body)   # family ids -> the folders of body.variant; from here on everything sees real cars
    except HTTPException as e:
        raise ServerError(e.status_code, str(e.detail)) from e
    if not (body.practice_min or body.qualify_min or body.race_laps or body.race_min):
        raise ServerError(400, "enable at least one session (practice, qualify or race)")
    cars = list(dict.fromkeys(e.model for e in body.entries)) if body.entries else body.cars
    if (len(body.entries) or body.max_clients) > settings.max_slots:
        raise ServerError(400, f"this plan allows {settings.max_slots} slots per server at most (asked for {len(body.entries) or body.max_clients})")
    check_pitboxes(body.track, body.track_config, len(body.entries) or body.max_clients)
    skins = check_content(body, cars)
    asked = body.pace_source
    body = check_pace_lines(default_pace(body), held)
    wanted_setups = {e.fixed_setup for e in body.entries if e.fixed_setup} | set(body.car_setups.values())
    missing_setups = sorted(n for n in wanted_setups if not (content.setups_dir() / f"{n}.ini").is_file())
    if missing_setups:
        raise ServerError(400, f"setups not uploaded: {', '.join(missing_setups)}")
    guids = [g for e in body.entries for g in e.guid.split(";") if g]
    if len(guids) != len(set(guids)):
        raise ServerError(400, "a Steam ID appears in more than one entry")
    if body.locked and not guids:
        raise ServerError(400, "a locked entry list needs at least one entry with a Steam ID (nobody could join)")
    if not body.pickup and not guids:   # (measured on the real acServer: without pickup mode a driver the entry list does not name gets «LOOKING INTO DRIVERS» and a closed connection)
        raise ServerError(400, "without pickup mode every driver must be named in the entry list: give at least one entry a Steam ID (nobody could join)")
    inst = supervisor.get(s.id)
    old_snapshot = (s.session or {}).get("rulebook_snapshot")
    new_snapshot = body.rulebook_snapshot.model_dump() if body.rulebook_snapshot else None
    if (inst and inst.running and inst.acsp
            and (inst.acsp.session or {}).get("session_type") == 3
            and (old_snapshot != new_snapshot or
                 (s.session or {}).get("rulebook_league_id") != body.rulebook_league_id)):
        raise ServerError(409, "race in progress: the applied rulebook is frozen")
    cfg = {name: dict(kv) for name, kv in s.config.items()}
    srv = cfg.setdefault("SERVER", {})
    slots = len(body.entries) or body.max_clients
    srv.update(NAME=body.name, PASSWORD=body.password, TRACK=body.track, CONFIG_TRACK=body.track_config,
               CARS=";".join(cars), MAX_CLIENTS=slots, LOCKED_ENTRY_LIST=int(body.locked),
               PICKUP_MODE_ENABLED=int(body.pickup))
    if body.admin_password is not None:
        srv["ADMIN_PASSWORD"] = body.admin_password
    srv.update(LOOP_MODE=int(body.loop), REVERSED_GRID_RACE_POSITIONS=body.reversed_grid)
    for key, value in (("SLEEP_TIME", 1), ("REGISTER_TO_LOBBY", 0)):
        srv.setdefault(key, value)  # without SLEEP_TIME acServer spins a core; without weather it panics
    for sec in ("PRACTICE", "QUALIFY", "RACE"):
        cfg.pop(sec, None)
    if body.practice_min:
        cfg["PRACTICE"] = {"NAME": "Practice", "TIME": body.practice_min, "IS_OPEN": 1}
    if body.qualify_min:
        cfg["QUALIFY"] = {"NAME": "Qualify", "TIME": body.qualify_min, "IS_OPEN": 1}
    if body.race_laps:
        cfg["RACE"] = {"NAME": "Race", "LAPS": body.race_laps, "WAIT_TIME": body.race_wait_s, "IS_OPEN": 1}
    elif body.race_min:   # timed race: acServer ends it when the time is up (LAPS=0)
        cfg["RACE"] = {"NAME": "Race", "LAPS": 0, "TIME": body.race_min, "WAIT_TIME": body.race_wait_s, "IS_OPEN": 1}
    timed = bool(body.race_min) and not body.race_laps
    if srv.get("RACE_OVER_TIME") in (None, 180):   # (acServer's own default is 30 s when the key is missing: the rest of the grid would not get to cross the line. 10 min in a race by TIME, where the others finish up to a lap behind the winner; 3 min by laps. 180 is the value this manager used to write: it is raised, any other one is somebody's choice)
        srv["RACE_OVER_TIME"] = 600 if timed else 180
    if any(st.kind == "qualify" and (st.stage is not None or st.run_interval_s is not None) for st in body.sequence or []):
        srv.pop("QUALIFY_MAX_WAIT_PERC", None)   # (the knockout stages and the single runs are timed to the second by the manager: no extra time unless the admin says so in the options)
    elif srv.get("QUALIFY_MAX_WAIT_PERC") is None:   # (measured on acServer: with the key missing a qualifying ENDS AT 0 even with cars still on their lap; with it, the session waits up to best lap x this % for the cars that have not crossed the line yet. 120 is Kunos' own default value; 0 = none)
        srv["QUALIFY_MAX_WAIT_PERC"] = 120
    _apply_options(cfg, srv, body.options)
    if not any(k.startswith("WEATHER_") for k in cfg):
        cfg["WEATHER_0"] = dict(DEFAULT_WEATHER)
    old_est = timeline.race_est(s)
    est = old_est if body.race_est_min is None else body.race_est_min   # a client that does not know the field (a preset, an old event) must not wipe it
    new_sequence = [st.model_dump() for st in body.sequence] if body.sequence else None
    new_cycle = (s.session or {}).get("sequence") != new_sequence
    if body.restart or _clock_key(cfg) != _clock_key(s.config) or est != old_est or (s.session or {}).get("sequence") != new_sequence:
        s.anchor_index = s.anchor_at = None   # a different session set-up (or a real restart, or a race that lasts otherwise): the clock starts over with the next start
    s.config = cfg
    s.welcome = body.welcome.strip()
    old_pace, old_kmh = pace_guid_of(s.session), (s.session or {}).get("pace_kmh")
    old_rolling = live_rc.rolling_mode(s.session)
    s.session = {**body.model_dump(exclude={"admin_password", "restart"}), "race_est_min": est}
    s.session["rulebook_revision"] = (hashlib.sha256(body.rulebook_snapshot.model_dump_json().encode()).hexdigest()
                                      if body.rulebook_snapshot else None)
    bop = {m: (c.ballast, c.restrictor) for c in ([] if body.endurance_off else body.classes) for m in c.models}   # a class's balance of performance, by car model: below the slot's own value, above the session's general one
    if body.entries:   # (SPECTATOR_MODE is always 0: acServer panics on 1, "Spectator mode not supported"; a caster is a normal slot that sits in the pits, `spectator` only drops his ballast/restrictor)
        s.entry_list = [
            {"MODEL": e.model, "SKIN": e.skin or _skin_for(skins, e.model, body.random_skins), "SPECTATOR_MODE": 0,
             "DRIVERNAME": e.team if e.team and ";" in e.guid and not e.spectator else e.driver_name, "TEAM": e.team,   # (a shared car is the TEAM's: acServer shows this one name to everybody, whoever drives)
             "GUID": e.guid, "BALLAST": e.ballast or (0 if e.spectator else bop.get(e.model, (0, 0))[0] or body.ballast), "RESTRICTOR": e.restrictor or (0 if e.spectator else bop.get(e.model, (0, 0))[1] or body.restrictor),   # (the pace car / a spectator is not weighed down)
            
             **({"FIXED_SETUP": f"{setup}.ini"} if (setup := e.fixed_setup or body.car_setups.get(e.model)) else {})}   # its own setup, else the one set for its car
            for e in body.entries
        ]
    else:  # one open slot per client: the models in the counts asked for (grouped), or in turns; the skin is the pack's first (clients pick their own)
        plan = [car for car, n in body.car_counts.items() for _ in range(n)] if body.car_counts else [cars[i % len(cars)] for i in range(body.max_clients)]
        s.entry_list = [
            {"MODEL": car, "SKIN": _skin_for(skins, car, body.random_skins), **({"BALLAST": b} if (b := bop.get(car, (0, 0))[0] or body.ballast) else {}), **({"RESTRICTOR": r} if (r := bop.get(car, (0, 0))[1] or body.restrictor) else {}),
             **({"FIXED_SETUP": f"{body.car_setups[car]}.ini"} if car in body.car_setups else {})}
            for car in plan
        ]
    cap = min(settings.max_slots, content.pitboxes(body.track, body.track_config) or settings.max_slots)
    booked = book_pace_slot(s.entry_list, pace_guid_of(s.session) or "", body.pace_bot_car if body.pace_source == "bot" else "", cap)
    if booked is None and body.pace_source != asked == "real":   # (nobody asked for the bot: a full grid is loaded without it, as always)
        s.session["pace_source"] = "real"
    elif booked is None:
        if not held:   # (a scheduled event loading itself must still start)
            sess.rollback()
            raise ServerError(400, f"no slot left for the pace car: all {cap} are taken. Free one entry or run without a pace car")
        log.warning("pace car: no slot left on server %s; it starts without one booked", s.id)
    else:
        s.entry_list = booked
        srv["MAX_CLIENTS"] = len(booked)
    if new_cycle:   # (the same sequence applied again leaves a cycle that is being played alone; only here: a refused apply must not touch it)
        from app import knockoutlive
        knockoutlive.clear(s.id)   # another sequence: no knockout cycle carries over
    s.updated_at = datetime.now(UTC)
    sess.add(s)
    sess.commit()
    sess.refresh(s)
    from app.league import invalidate_rule_cache  # late: league imports the session schemas
    invalidate_rule_cache(server_id)
    inst = supervisor.get(server_id)
    practicekeep.clear(server_id)   # a new set-up: the practice kept from the old one is not this one's
    if inst and inst.acsp:
        inst.acsp.keep_off = True   # (a server still running the old practice must not save it again; a restart makes a new client)
    if inst:
        inst.nascar_config = (s.session or {}).get("nascar")
        inst.cuts_off = tuple(body.cuts_off)
        if inst.acsp:
            inst.acsp.board.slot_guids = endurance.slot_guids(s.entry_list)
            inst.acsp.board.shared = frozenset(inst.acsp.board.slot_guids)   # (a swap car added or taken out by this set-up)
            inst.acsp.endurance_rules = endurance.rules_of(s.session)
            inst.acsp.slot_teams = endurance.slot_teams(s.entry_list)
        if live_rc.rolling_mode(s.session) != old_rolling:   # (the same again must not undo the style the director chose since)
            live_rc.load_rolling(server_id, inst, s.session)
        new_pace = pace_guid_of(s.session)
        if pace_changed(new_pace, body.pace_kmh, old_pace, old_kmh):   # the same one again must not undo what the director did since (a change to "off" takes effect at the next start: a pace car the director already named stays)
            inst.pace_steam_id, inst.pace_kmh = new_pace, body.pace_kmh
    result = ApplyResult()
    if body.restart:
        try:
            async with (nullcontext() if held else server_lock(server_id)):   # stop + start as ONE step: a wake / API start / event end cannot slip in between
                await supervisor.stop(server_id)
                await start_unlocked(server_id, sess)
            result.restarted = True
        except ServerError as e:
            result.start_error = e   # saved, but not running: reported, not hidden behind a bare refusal
    return result


async def start(sess: Session, server_id: int, held: bool = False) -> dict:
    """Start a server (its INI files are written under the lock too: two starts never rewrite them while acServer reads them)."""
    async with (nullcontext() if held else server_lock(server_id)):
        return await start_unlocked(server_id, sess)


async def stop(server_id: int) -> None:
    async with server_lock(server_id):
        running = supervisor.get(server_id)
        was = getattr(running, "nascar_config", None)
        if await supervisor.stop(server_id):
            supervisor.notify_stopped(server_id, was)   # (the director's stop: the session is over. The stop inside an apply with restart is another path and does not call this)


async def adopt_running(sess: Session) -> int:
    """At boot: take back every acServer a previous manager process left running (see supervisor.adopt)."""
    n = 0
    for s in sess.exec(select(Server)).all():
        p = ports(s.base_port)
        inst = await supervisor.adopt(
            s.id, Path(settings.data_dir) / "instances" / str(s.id),
            acsp_remote_port=p["plugin"], acsp_local_port=p["plugin_local"], car_slots=len(s.entry_list), http_port=p["http_internal"],
            nascar_config=(s.session or {}).get("nascar"), rolling=live_rc.formation_style(s.id, s.session),
            cuts_off=tuple((s.session or {}).get("cuts_off") or ()),
        )
        if inst:
            inst.pace_steam_id = pace_guid_of(s.session)
            inst.pace_kmh = (s.session or {}).get("pace_kmh")
            inst.set_weather_plan(s.weather_plan, s.config)
        n += inst is not None
    return n

