"""Server CRUD, server_cfg.ini / entry_list.ini rendering, and start/stop."""

from __future__ import annotations

import asyncio
import configparser
import logging
import threading
from contextlib import contextmanager
import time
from datetime import UTC, datetime
from pathlib import Path

import json
import os
import struct
import zlib
from pydantic import BaseModel, Field
from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, PlainTextResponse
from sqlalchemy import func
from sqlmodel import select

from app import racesave, sessionswitch, supervisor
from app import csp
from app.live import cspweather
from app.auth import CurrentUser, require
from app.config import settings
from app.db import SessionDep
from app.live import acsp
from app.live.acsp import ACSPClient
from app.models import Activity, ChampionshipEvent, Incident, Penalty, Schedule, Server, Setting
from app.services import ini_generator, server_service
from app.services.server_service import ServerError, check_slots, adopt_running, server_lock, stop_instance, write_instance as _write_instance  # noqa: F401 - re-exported
from app.results import unsaved_race_finish, apply_penalties, join_guids_for, non_racing_for, parse_result_file, penalties_for, result_details
from app.schemas.servers import (  # noqa: F401 - re-exported: other modules import these names from here
    Scalar,
    ServerIn,
    ServerOut,
    WeatherIn,
    DynamicTrackIn,
    OptionsIn,
    EntryIn,
    SessionIn,
    AppliedOut,
    WakeIn,
    WeatherEntryIn,
    LiveWeatherIn,
    WeatherPlanIn,
    CspWeatherIn,
    LiveTimeIn,
    CspExtraIn,
    CspScriptsIn,
    LimitsIn,
    ChatIn,
    KickIn,
    SetSessionIn,
    GridIn,
    AdminCommandIn,
)

log = logging.getLogger("acmanager.servers")

router = APIRouter(prefix="/servers", tags=["servers"])
# Live moderation actions: stewards may use these; everything else on `router` is admin-write.
steward = APIRouter(prefix="/servers", tags=["servers"], dependencies=[Depends(require("steward"))])


_ports = server_service.ports


def _out(s: Server) -> ServerOut:
    return ServerOut(
        id=s.id,
        name=s.name,
        base_port=s.base_port,
        ports=_ports(s.base_port),
        config=s.config,
        entry_list=s.entry_list,
        wake=s.wake,
        stewards=s.stewards,
        limits={"cpu_percent": s.cpu_limit, "mem_mb": s.mem_limit_mb, "enforced": settings.limits_scope in ("user", "system")},
        welcome=s.welcome,
        csp_extra=s.csp_extra,
        start_lock=csp.start_locked(s.csp_off),
        csp_scripts={k: k not in csp.scripts_off(s.csp_off) for k in ("hub", "trainer", "nascar")},
        weather_plan=s.weather_plan,
        session=s.session,
        max_slots=settings.max_slots,
        integrity=s.integrity,
        integrity_extras=s.integrity_extras,
    )


# --- INI rendering -----------------------------------------------------------

_render_ini = ini_generator.render_ini


def render_server_cfg(s: Server) -> str:
    """server_cfg.ini with allocated ports merged into [SERVER] (user values win)."""
    return ini_generator.server_cfg(s.config, _ports(s.base_port), bool(s.welcome or csp.extra_for(s.id, s.csp_extra, s.csp_off, s.session).strip()), csp.hub_enabled(s.csp_off), csp.min_build_for(s.csp_off), s.entry_list, csp.start_locked(s.csp_off))


def render_entry_list(s: Server) -> str:
    return ini_generator.entry_list(s.entry_list)


# --- persistence helpers ---------------------------------------------------

def _get(sess: SessionDep, server_id: int) -> Server:
    s = sess.get(Server, server_id)
    if not s:
        raise HTTPException(404, "server not found")
    return s


_alloc_lock = threading.Lock()   # ponytail: one manager process (handlers run in threads); the UNIQUE(base_port) index (migration 002) makes a duplicate fail instead of overlapping, if there are ever several


def _alloc_base_port(sess: SessionDep) -> int:
    taken = set(sess.exec(select(Server.base_port)).all())
    for base in range(settings.port_range_start, settings.port_range_end, 4):
        if base not in taken:
            return base
    raise HTTPException(507, "no free port block in configured range")


def _alloc_id(sess: SessionDep) -> int:
    """Persistent high-water mark; called under _alloc_lock in the create transaction."""
    seq = sess.get(Setting, "server_id_seq")
    high = seq.value if seq else 0
    if type(high) is not int or high < 0:
        raise RuntimeError("invalid server_id_seq")
    for column in (Server.id, Activity.server_id, Incident.server_id, Penalty.server_id,
                   Schedule.server_id, ChampionshipEvent.server_id):
        high = max(high, sess.exec(select(func.max(column))).one() or 0)
    instances = Path(settings.data_dir) / "instances"
    if instances.exists():
        high = max(high, max((int(p.name) for p in instances.iterdir()
                              if p.is_dir() and p.name.isascii() and p.name.isdecimal()), default=0))
    next_id = high + 1
    if seq is None:
        seq = Setting(key="server_id_seq", value=next_id)
    else:
        seq.value = next_id
    sess.add(seq)
    return next_id


# --- routes --------------------------------------------------------------

@router.post("", response_model=ServerOut, status_code=201)
def create(body: ServerIn, sess: SessionDep) -> ServerOut:
    with _http():
        check_slots(body.config, body.entry_list)
    with _alloc_lock:   # choosing the block and committing it are one step: two simultaneous creates must not get the same ports
        s = Server(
            id=_alloc_id(sess),
            name=body.name,
            config=body.config,
            entry_list=body.entry_list,
            base_port=_alloc_base_port(sess),
        )
        sess.add(s)
        sess.commit()
    sess.refresh(s)
    return _out(s)


@router.get("", response_model=list[ServerOut])
def list_servers(sess: SessionDep) -> list[ServerOut]:
    return [_out(s) for s in sess.exec(select(Server)).all()]


@router.get("/{server_id}", response_model=ServerOut)
def get_server(server_id: int, sess: SessionDep) -> ServerOut:
    return _out(_get(sess, server_id))


_IMAGE_LIMIT = 1024 * 1024


def _image(data: bytes) -> str:
    """Accept a complete PNG container, not an extension or Content-Type claim."""
    if len(data) >= 8 and data.startswith(b"\x89PNG\r\n\x1a\n"):
        i, image, compressed = 8, False, bytearray()
        expected = 0
        depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
        while i + 12 <= len(data):
            size = struct.unpack_from(">I", data, i)[0]
            end = i + 12 + size
            if end > len(data):
                break
            kind = data[i + 4:i + 8]
            if zlib.crc32(data[i + 4:i + 8 + size]) & 0xffffffff != struct.unpack_from(">I", data, i + 8 + size)[0]:
                break
            if kind == b"IHDR" and i == 8 and size == 13:
                width, height, bit_depth, color, comp, filt, interlace = struct.unpack_from(">IIBBBBB", data, i + 8)
                image = (0 < width <= 4096 and 0 < height <= 4096 and comp == 0 and filt == 0
                         and interlace in (0, 1) and color in depths and bit_depth in depths[color])
                if image:
                    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
                    passes = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
                              (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2)) if interlace else ((0, 0, 1, 1),)
                    expected = sum(((height - y + sy - 1) // sy) * (1 + (((width - x + sx - 1) // sx) * bit_depth * channels + 7) // 8)
                                   for x, y, sx, sy in passes if width > x and height > y)
                    image = expected <= 64 * 1024 * 1024
            if kind == b"IDAT" and image:
                compressed.extend(data[i + 8:i + 8 + size])
            if kind == b"IEND" and size == 0 and end == len(data) and image and compressed:
                stream = zlib.decompressobj()
                try:
                    pixels = stream.decompress(bytes(compressed), expected + 1)
                    if len(pixels) == expected and stream.eof and not stream.unused_data and not stream.unconsumed_tail:
                        return "png"
                except zlib.error:
                    break
            i = end
    raise HTTPException(400, "imagen PNG no válida")


@router.get("/{server_id}/loading-image")
def loading_image_status(server_id: int, sess: SessionDep) -> dict:
    _get(sess, server_id)
    saved = sess.get(Setting, f"loading_image:{server_id}")
    return {"uploaded": bool(saved and saved.value.get("filename"))}


@router.post("/{server_id}/loading-image", dependencies=[Depends(require("admin"))])
async def upload_loading_image(server_id: int, request: Request, sess: SessionDep) -> dict:
    _get(sess, server_id)
    try:
        if int(request.headers.get("content-length", "0")) > _IMAGE_LIMIT:
            raise HTTPException(413, "imagen demasiado grande")
    except ValueError as exc:
        raise HTTPException(400, "Content-Length inválido") from exc
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > _IMAGE_LIMIT:
            raise HTTPException(413, "imagen demasiado grande")
    ext = _image(bytes(data))
    directory = Path(settings.data_dir) / "loading-images"
    filename = f"{server_id}.{ext}"
    temporary = directory / f".{server_id}.{ext}.{os.urandom(8).hex()}"
    def store():
        directory.mkdir(parents=True, exist_ok=True)
        try:
            temporary.write_bytes(data)
            temporary.replace(directory / filename)
        finally:
            temporary.unlink(missing_ok=True)
    await asyncio.to_thread(store)
    key = f"loading_image:{server_id}"
    saved = sess.get(Setting, key) or Setting(key=key)
    saved.value = {"filename": filename}
    sess.add(saved)
    sess.commit()
    return {"uploaded": True}


def _bot_keeps_its_lines(s: Server, config: dict) -> None:
    """A raw config edit moves the track without going through `apply`: while the applied session names the pace bot, the new track must have its lines too (the same refusal as `apply`)."""
    if (s.session or {}).get("pace_source") != "bot":
        return
    from app import pitentry   # (late: like the other helpers of this module that reach the content)
    srv = (config or {}).get("SERVER") or {}
    track, layout = csp.clean_track(str(srv.get("TRACK") or "")), str(srv.get("CONFIG_TRACK") or "")
    if track and not pitentry.bot_ready(track, layout):
        raise HTTPException(409, server_service.no_lines_detail(track, layout))


@router.patch("/{server_id}", response_model=ServerOut)
def update(server_id: int, body: ServerIn, sess: SessionDep) -> ServerOut:
    s = _get(sess, server_id)
    with _http():
        check_slots(body.config, body.entry_list)
    _bot_keeps_its_lines(s, body.config)
    s.name, s.config, s.entry_list = body.name, body.config, body.entry_list
    s.updated_at = datetime.now(UTC)
    sess.add(s)
    sess.commit()
    sess.refresh(s)
    return _out(s)


@router.delete("/{server_id}", status_code=204)
async def delete(server_id: int, sess: SessionDep) -> None:
    def drop() -> None:   # the blocking SQLite commit runs off the event loop, still under the per-server lock
        s = _get(sess, server_id)
        inst = supervisor.get(server_id)
        if inst and inst.running:
            raise HTTPException(409, "stop the server before deleting it")
        sess.delete(s)
        sess.commit()

    async with server_service.server_lock(server_id):
        work = asyncio.ensure_future(asyncio.to_thread(drop))
        try:
            await asyncio.shield(work)
        finally:
            if not work.done():   # cancelled: a thread cannot be stopped, so keep the lock and the session until it ends
                await asyncio.wait({work})


@router.get("/{server_id}/server_cfg.ini", response_class=PlainTextResponse)
def server_cfg_ini(server_id: int, sess: SessionDep) -> str:
    return render_server_cfg(_get(sess, server_id))


@router.get("/{server_id}/entry_list.ini", response_class=PlainTextResponse)
def entry_list_ini(server_id: int, sess: SessionDep) -> str:
    return render_entry_list(_get(sess, server_id))


@router.put("/{server_id}/server_cfg.ini", response_model=ServerOut)
async def upload_server_cfg_ini(server_id: int, request: Request, sess: SessionDep) -> ServerOut:
    """Raw INI in -> parsed into the structured config (headless file-transfer path)."""
    s = _get(sess, server_id)
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str
    cp.read_string((await request.body()).decode())
    config = {sec: dict(cp[sec]) for sec in cp.sections()}
    with _http():
        check_slots(config, s.entry_list)
    _bot_keeps_its_lines(s, config)
    s.config = config
    s.updated_at = datetime.now(UTC)
    sess.add(s)
    sess.commit()
    sess.refresh(s)
    return _out(s)


@router.put("/{server_id}/entry_list.ini", response_model=ServerOut)
async def upload_entry_list_ini(server_id: int, request: Request, sess: SessionDep) -> ServerOut:
    s = _get(sess, server_id)
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str
    cp.read_string((await request.body()).decode())
    car_sections = sorted(
        (sec for sec in cp.sections() if sec.startswith("CAR_")),
        key=lambda sec: int(sec.split("_", 1)[1]),
    )
    entries = [dict(cp[sec]) for sec in car_sections]
    with _http():
        check_slots(s.config, entries)
    s.entry_list = entries
    s.updated_at = datetime.now(UTC)
    sess.add(s)
    sess.commit()
    sess.refresh(s)
    return _out(s)


def _restart_weather(s: Server) -> None:
    inst = supervisor.get(s.id)
    if inst:
        inst.set_weather_plan(s.weather_plan, s.config)


@router.put("/{server_id}/weather_plan", response_model=ServerOut)
async def set_weather_plan(server_id: int, body: WeatherPlanIn, sess: SessionDep) -> ServerOut:   # async: the director is a task of the event loop
    """The weather this server plays to CSP clients (hidden chat commands, see app/live/cspweather.py): a list of weathers per session (as in AC Server Manager)
    or the live weather of a place. Starts at once on a running server, otherwise at its next start."""
    s = _get(sess, server_id)
    s.weather_plan = body.model_dump()
    sess.add(s)
    sess.commit()
    sess.refresh(s)
    _restart_weather(s)
    return _out(s)


@router.delete("/{server_id}/weather_plan", status_code=204)
async def clear_weather_plan(server_id: int, sess: SessionDep) -> None:
    s = _get(sess, server_id)
    s.weather_plan = None
    sess.add(s)
    sess.commit()
    _restart_weather(s)


@steward.post("/{server_id}/csp_weather")
def send_csp_weather(server_id: int, body: CspWeatherIn, sess: SessionDep) -> dict:
    """Send these conditions to every CSP client once, right now (a test, or a manual weather change). A running plan overwrites them at its next step."""
    _get(sess, server_id)
    text = cspweather.command({**body.model_dump(), "upcoming": body.current if body.upcoming is None else body.upcoming}, int(time.time()))
    _acsp(server_id).send(acsp.encode_broadcast_chat(text))
    return {"sent": True, "chars": len(text)}


@steward.post("/{server_id}/live_time")
async def set_live_time(server_id: int, body: LiveTimeIn, sess: SessionDep) -> dict:   # async: the director is a task of the event loop
    """Change the time of day of the running session now (the weather plan's clock; see WeatherDirector.set_time). Not saved: the next start goes back to the start time of the form.
    409 when no plan is running (the server's own weather has no clock we can move): save a CSP weather first."""
    _get(sess, server_id)
    inst = supervisor.get(server_id)
    if not inst or not inst.running or not inst.director:
        raise HTTPException(409, "no CSP weather plan is running on this server")
    inst.director.set_time(body.time)
    return {"time": body.time}


@router.put("/{server_id}/csp_extra", response_model=ServerOut)
def set_csp_extra(server_id: int, body: CspExtraIn, sess: SessionDep) -> ServerOut:
    """Custom Shaders Patch extra options of this server (`[SCRIPT_n]`, `[EXTRA_RULES]`...), sent to CSP clients hidden in the welcome message
    (app/csp.py). Written to `cfg/welcome.txt` the next time the server starts or a session is applied; kept across sessions."""
    s = _get(sess, server_id)
    s.csp_extra = body.text.strip()
    sess.add(s)
    sess.commit()
    sess.refresh(s)
    return _out(s)


@router.put("/{server_id}/csp_scripts", response_model=ServerOut)
def set_csp_scripts(server_id: int, body: CspScriptsIn, sess: SessionDep) -> ServerOut:
    """Which OPR CSP scripts this server sends (hub, trainer + telemetry). All on by default; the change reaches drivers when the server starts or a session is applied (welcome.txt)."""
    s = _get(sess, server_id)
    nascar = ("nascar" not in csp.scripts_off(s.csp_off)) if body.nascar is None else body.nascar   # (a panel that does not know the switch leaves it as it was)
    startlock = csp.start_locked(s.csp_off) if body.startlock is None else body.startlock
    s.csp_off = ",".join(k for k, on in (("hub", body.hub), ("trainer", body.trainer), ("nascar", nascar), ("startlock", startlock)) if not on)
    sess.add(s)
    sess.commit()
    sess.refresh(s)
    return _out(s)


class RulesIn(BaseModel):
    preset: str | None = None   # a rulebook preset name (GET /championships/rulebook/presets) the server starts from; None = the defaults
    detectors: dict = Field(default_factory=dict)   # only what this server changes over the preset: {drs: {...}, cuts: {...}, flags: {yellow: "off"}, blue: {...}, ...} (app/rulebook.py Detectors)
    neutralization: dict = Field(default_factory=dict)   # the automatic VSC/FCY/SC over the preset: {mode: "off", default_mode: "FCY", mode_by_category: {...}, pileup: {...}} (app/rulebook.py Neutralization; live by default)


def _server_neutralization(s: Server) -> dict:
    """The automatic neutralization of THIS server alone: the preset under its own settings, WITHOUT the rulebook of a league event running on it (what a server screen shows and edits: a league's value is never copied into the server)."""
    from app import league
    from app.rulebook import PRESETS, Neutralization
    srules = s.rules or {}
    preset = PRESETS.get(srules.get("preset") or "")
    return Neutralization.model_validate(league._deep_merge(preset.neutralization.model_dump() if preset else {}, srules.get("neutralization") or {})).model_dump()


def _league_overrides(s: Server) -> dict | None:
    """The league whose event is running on this server and which sections of its rulebook decide over what this screen edits (None = none runs here)."""
    from sqlmodel import Session as _S
    from app import league
    from app.db import engine
    with _S(engine) as other:   # (its own session: `s` belongs to the request's)
        return league.running_league_overrides(other, s.id)


def _rules_view(s: Server) -> dict:
    from app import league
    from app.rulebook import PRESETS
    det, _ = league.server_detectors(s)
    from app.live import trackshape
    ses = s.session or {}
    advice = trackshape.blue_advice(trackshape.geometry(ses.get("track"), ses.get("track_config")))
    return {"blue_advice": advice, "preset": (s.rules or {}).get("preset"), "detectors": (s.rules or {}).get("detectors") or {}, "neutralization": (s.rules or {}).get("neutralization") or {}, "effective": det.model_dump(), "effective_neutralization": league.effective_rules(s.id)["neutralization"], "server_neutralization": _server_neutralization(s), "league_overrides": _league_overrides(s), "presets": sorted(PRESETS)}


@router.get("/{server_id}/rules")
def get_rules(server_id: int, sess: SessionDep) -> dict:
    """The race rules of this SERVER (flags, DRS, track limits, give-back): its preset, what it changed over it, and the result. They apply to every session it runs, with or without a league; a league
    event only overrides what its rulebook says (app/league.py `effective_rules`)."""
    return _rules_view(_get(sess, server_id))


def _check_rules(preset: str | None, detectors: dict, neutralization: dict) -> None:
    """422 for what the rulebook models would not accept (the same checks for the whole-document PUT and the per-section PATCH)."""
    from pydantic import ValidationError
    from app import league
    from app.rulebook import PRESETS, Detectors, Neutralization
    if len(json.dumps(detectors)) > 20000 or len(json.dumps(neutralization)) > 5000:
        raise HTTPException(422, "rules too large")
    if preset is not None and preset not in PRESETS:
        raise HTTPException(422, f"unknown preset {preset!r}")
    try:
        Detectors.model_validate(league._deep_merge(PRESETS[preset].detectors.model_dump() if preset else {}, detectors))
        Neutralization.model_validate(league._deep_merge(PRESETS[preset].neutralization.model_dump() if preset else {}, neutralization))
    except ValidationError as e:
        raise HTTPException(422, str(e.errors(include_url=False, include_context=False)[:3])) from e


def _store_rules(sess, s: Server, server_id: int, preset: str | None, detectors: dict, neutralization: dict) -> dict:
    """Refuse during a race (a rule must not change under the drivers), save, drop the live cache."""
    from app import league
    inst = supervisor.get(server_id)
    if inst and inst.running and inst.acsp and (inst.acsp.session or {}).get("session_type") == 3:
        raise HTTPException(409, "race in progress: the rules are frozen")
    previous_apps = league.server_detectors(s)[0].required_apps
    s.rules = {"preset": preset, "detectors": detectors, "neutralization": neutralization} if (preset or detectors or neutralization) else None
    sess.add(s)
    sess.commit()
    sess.refresh(s)
    league.invalidate_rule_cache(server_id)
    if previous_apps != league.server_detectors(s)[0].required_apps:
        from app import anticheat_action
        anticheat_action.clear_apps(server_id)
    return _rules_view(s)


@router.put("/{server_id}/rules")
def set_rules(server_id: int, body: RulesIn, sess: SessionDep) -> dict:
    """Replace this server's rules (the WHOLE document: what is not sent is gone; the admin screen uses PATCH). Refused while a race is running on it; the live race control reads the new ones within 30 s."""
    s = _get(sess, server_id)
    _check_rules(body.preset, body.detectors, body.neutralization)
    return _store_rules(sess, s, server_id, body.preset, body.detectors, body.neutralization)


class RulesPatch(BaseModel):
    """What to change, by section; a key that is not sent is left as it is. `preset` (only when the key is sent; None = the defaults); `detectors` / `neutralization`: {section: its WHOLE new value} - a `null` is a value
    too (cuts / drs: switched off on purpose, over what the preset says); `reset`: ["detectors.drs", "neutralization.pileup"] = those sections go back to the preset's / the default."""
    preset: str | None = None
    detectors: dict = Field(default_factory=dict)
    neutralization: dict = Field(default_factory=dict)
    reset: list[str] = Field(default_factory=list, max_length=40)


def _merge_sections(old: dict, changes: dict, dropped: set[str]) -> dict:
    out = {**(old or {}), **changes}
    for k in dropped:
        out.pop(k, None)
    return out


_rules_lock = threading.Lock()   # ponytail: one process, one lock: two PATCHes of different sections at the same moment must not lose one (read, merge, write inside it)


@router.patch("/{server_id}/rules")
def patch_rules(server_id: int, body: RulesPatch, sess: SessionDep) -> dict:
    """Change SOME sections of this server's rules and keep the rest (a screen that shows one section cannot erase another's: the neutralization, the flags...). Same validation and the same freeze during a race."""
    from app.rulebook import Detectors, Neutralization
    s = _get(sess, server_id)
    fields = {"detectors": Detectors.model_fields, "neutralization": Neutralization.model_fields}
    bad = [r for r in body.reset if r.partition(".")[2] not in fields.get(r.partition(".")[0], ())]
    if bad:
        raise HTTPException(422, f"reset takes 'detectors.<section>' or 'neutralization.<key>' of the rulebook: {bad[:3]}")
    drop = lambda scope: {r.partition(".")[2] for r in body.reset if r.partition(".")[0] == scope}
    with _rules_lock:
        sess.refresh(s)   # (what another request saved a moment ago)
        cur = s.rules or {}
        preset = body.preset if "preset" in body.model_fields_set else cur.get("preset")
        detectors = _merge_sections(cur.get("detectors"), body.detectors, drop("detectors"))
        neutralization = _merge_sections(cur.get("neutralization"), body.neutralization, drop("neutralization"))
        _check_rules(preset, detectors, neutralization)
        return _store_rules(sess, s, server_id, preset, detectors, neutralization)


@router.put("/{server_id}/limits", response_model=ServerOut)
def set_limits(server_id: int, body: LimitsIn, sess: SessionDep) -> ServerOut:
    """CPU and RAM caps of this server, enforced by the OS from its next start (a running acServer keeps the ones it started with)."""
    s = _get(sess, server_id)
    s.cpu_limit, s.mem_limit_mb = body.cpu_percent, body.mem_mb
    sess.add(s)
    sess.commit()
    sess.refresh(s)
    return _out(s)


@router.put("/{server_id}/wake", response_model=ServerOut)
def set_wake(server_id: int, body: WakeIn, sess: SessionDep) -> ServerOut:
    """When a player trying to join a stopped server starts it: never / inside an event's window / always. See app/wake.py."""
    s = _get(sess, server_id)
    s.wake = body.mode
    sess.add(s)
    sess.commit()
    sess.refresh(s)
    return _out(s)


@router.get("/{server_id}/status")
def status(server_id: int, sess: SessionDep) -> dict:
    _get(sess, server_id)
    inst = supervisor.get(server_id)
    if not inst:
        return {"running": False, "returncode": None, "uptime": 0.0}
    return {"running": inst.running, "returncode": inst.exit_code, "uptime": inst.uptime}


@router.get("/{server_id}/logs")
def logs(server_id: int, sess: SessionDep, tail: int = 200) -> dict:
    _get(sess, server_id)
    inst = supervisor.get(server_id)
    return {"lines": list(inst.log)[-tail:] if inst else []}


def result_path(server_id: int, filename: str) -> Path:
    if "/" in filename or filename in (".", ".."):
        raise HTTPException(400, "invalid filename")
    return Path(settings.data_dir) / "instances" / str(server_id) / "results" / filename


@steward.get("/{server_id}/endurance")
def endurance_report(server_id: int, sess: SessionDep, final: bool = False) -> dict:
    """Who drove each car and for how long this session, and the breaches of the time-at-the-wheel rules (`final=true`: the race is over, a driver short of min_drive_min counts).
    A suggestion for the stewards: the penalties are theirs to apply."""
    srv = _get(sess, server_id)
    inst = supervisor.get(server_id)
    if not inst or not inst.running or not inst.acsp:
        raise HTTPException(409, "server not running")
    from app import endurance
    slots = {i: str(e.get("GUID")).split(";") for i, e in enumerate(srv.entry_list or ()) if ";" in str(e.get("GUID") or "")}
    return {"rules": inst.acsp.endurance_rules, "cars": endurance.report(inst.acsp.board, inst.acsp.endurance_rules, time.time(), final, slots)}


@router.get("/{server_id}/results")
def list_results(server_id: int, sess: SessionDep, details: bool = False) -> list:
    """The file names (oldest first, as always) or, with ?details=1, [{filename, label, type, league, title, started_at}] newest first: what the selectors show."""
    srv = _get(sess, server_id)
    d = Path(settings.data_dir) / "instances" / str(server_id) / "results"
    if details:
        return result_details(sess, server_id, srv.name, d)
    return sorted(p.name for p in d.glob("*.json")) if d.exists() else []


@router.get("/{server_id}/results/{filename}")
def download_result(server_id: int, filename: str, sess: SessionDep) -> FileResponse:
    _get(sess, server_id)
    p = result_path(server_id, filename)
    if not p.is_file():
        raise HTTPException(404, "result not found")
    return FileResponse(p)


@router.get("/{server_id}/results/{filename}/parsed")
def parsed_result(server_id: int, filename: str, sess: SessionDep, raw: bool = False) -> dict:
    """The classification with the stewards' penalties applied (`raw=true`: what acServer wrote, except that a placeholder GUID is replaced by the driver's real Steam ID when it is certain)."""
    _get(sess, server_id)
    p = result_path(server_id, filename)
    if not p.is_file():
        raise HTTPException(404, "result not found")
    parsed = parse_result_file(p, lambda: join_guids_for(sess, p))
    if raw:
        return parsed
    from app.stewards.auto import materialize_penalties   # late: the stewards import this module
    prev = [q.stat().st_mtime for q in p.parent.glob("*.json") if q.stat().st_mtime < p.stat().st_mtime]
    if materialize_penalties(sess, server_id, filename, parsed, p.stat().st_mtime, max(prev, default=0.0)):
        sess.commit()   # a race no league counts: its live sanctions are written the first time anyone looks at the result
    out = non_racing_for(sess, server_id, filename)
    return {**apply_penalties(parsed, penalties_for(sess, server_id, filename), out), "non_racing": sorted(out)}   # (the site leaves these drivers out of its statistics)


# --- ACSP: live timing, chat, live map, admin actions ----------------------

def _acsp(server_id: int) -> ACSPClient:
    inst = supervisor.get(server_id)
    if not inst or not inst.acsp:
        raise HTTPException(409, "server not running or ACSP plugin not connected")
    return inst.acsp


@router.get("/{server_id}/session")
def session_info(server_id: int, sess: SessionDep) -> dict:
    _get(sess, server_id)
    return _acsp(server_id).session


@router.get("/{server_id}/cars")
async def cars(server_id: int, sess: SessionDep) -> dict[int, dict]:
    await asyncio.to_thread(_get, sess, server_id)
    return _acsp(server_id).snapshot()


@steward.post("/{server_id}/chat")
def send_chat(server_id: int, body: ChatIn, sess: SessionDep) -> dict:
    _get(sess, server_id)
    client = _acsp(server_id)
    if body.car_id is None:
        client.send(acsp.encode_broadcast_chat(body.message))
    else:
        client.send(acsp.encode_send_chat(body.car_id, body.message))
    return {"sent": True}


@steward.post("/{server_id}/kick/{car_id}")
async def kick(server_id: int, car_id: int, body: KickIn, sess: SessionDep) -> dict:
    await asyncio.to_thread(_get, sess, server_id)
    if not 0 <= car_id <= 255:
        raise HTTPException(422, "car slot must be between 0 and 255")
    client = _acsp(server_id)
    # The UDP event handler runs on this loop too: check identity and send without an await between them.
    if (client.cars.get(car_id) or {}).get("driver_guid") != body.driver_guid:
        raise HTTPException(409, "driver changed or disconnected; refresh the car list")
    client.send(acsp.encode_kick_user(car_id))
    return {"sent": True}


async def _switch(server_id: int, kind: str) -> dict:
    """One change at a time (app/sessionswitch.py): a second click while one is carried out, or just after, is a 409, not a second session."""
    try:
        return {"sent": True, **await sessionswitch.request(server_id, kind)}
    except (sessionswitch.SwitchBusy, sessionswitch.SwitchRefused) as e:
        raise HTTPException(409, str(e)) from e
    except LookupError as e:
        raise HTTPException(409, str(e)) from e


@steward.post("/{server_id}/next_session")
async def next_session(server_id: int, sess: SessionDep) -> dict:
    await asyncio.to_thread(_get, sess, server_id)
    return await _switch(server_id, "next")


@steward.post("/{server_id}/previous_session")
async def previous_session(server_id: int, sess: SessionDep) -> dict:
    """Back to the session before this one (a practice that went on to qualifying), with its configured length. A race that is finished is closed by acServer itself
    (it writes its result when it leaves the session, as with next_session)."""
    await asyncio.to_thread(_get, sess, server_id)
    return await _switch(server_id, "previous")


@steward.post("/{server_id}/restart_session")
async def restart_session(server_id: int, sess: SessionDep, force: bool = False) -> dict:
    prepared = await asyncio.to_thread(_before_restart, server_id, sess, force)
    return {**await _switch(server_id, "restart"), "saved": prepared.name if prepared else None}


def _before_restart(server_id: int, sess: SessionDep, force: bool):
    """RESTART_SESSION throws the session away and acServer writes no result on it: a race that already finished is saved first (app/racesave.py).
    If it cannot be written the restart is refused (500) unless `force`; a NASCAR race that is closing (its result comes with NEXT_SESSION) is refused too (409)."""
    _get(sess, server_id)
    client = _acsp(server_id)
    saved = None
    try:
        saved = racesave.save(server_id, client)
    except OSError as e:
        log.error("server %s: the finished race could not be saved before the restart: %s", server_id, e)
        if not force:
            raise HTTPException(500, "the result of the finished race could not be saved: nothing was restarted (retry, or force=true to lose it)") from e
    now = time.time()
    if not force and saved is None and unsaved_race_finish(racesave.results_dir(server_id), now, max_age=max(0.0, now - client.session_t0)):   # (a marker of an earlier session is not this one's)
        raise HTTPException(409, "a race is closing and its result is not saved yet: use next_session (acServer writes it), or force=true to lose it")
    return saved


@steward.post("/{server_id}/session_info")
def set_session_info(server_id: int, body: SetSessionIn, sess: SessionDep) -> dict:
    """Redefine one session of the running server (ACSP SET_SESSION_INFO): name, type, laps, length in seconds."""
    _get(sess, server_id)
    _acsp(server_id).send(acsp.encode_set_session_info(body.index, body.name, body.session_type, body.laps, body.time_min, body.wait_s))
    return {"sent": True}


@steward.put("/{server_id}/grid")
def set_grid(server_id: int, body: GridIn, sess: SessionDep, user: CurrentUser) -> dict:
    """The starting order of the next race (Steam IDs, pole first). It is kept in the database; in the last seconds of the practice / qualify before the race it is written into acServer's times (app/gridtimes.py)."""
    from app import gridtimes
    _get(sess, server_id)
    gridtimes.set_order(server_id, body.guids, user.username)
    return {"guids": gridtimes.get_order(server_id)}


@steward.get("/{server_id}/grid")
def get_grid(server_id: int, sess: SessionDep) -> dict:
    from app import gridtimes
    _get(sess, server_id)
    return {"guids": gridtimes.get_order(server_id)}


@steward.get("/{server_id}/grid/preview")
def grid_preview(server_id: int, sess: SessionDep) -> dict:
    """The order of the next race as it stands now and why each driver has his place (app/gridtimes.py preview): the director's own, or the one the guard will write from the session before."""
    from app import gridtimes
    _get(sess, server_id)
    inst = supervisor.get(server_id)
    return gridtimes.preview(server_id, inst.acsp if inst else None)


@steward.delete("/{server_id}/grid")
def delete_grid(server_id: int, sess: SessionDep) -> dict:
    from app import gridtimes
    _get(sess, server_id)
    return {"deleted": gridtimes.clear_order(server_id)}


@steward.post("/{server_id}/admin")
def admin_command(server_id: int, body: AdminCommandIn, sess: SessionDep) -> dict:
    _get(sess, server_id)
    _acsp(server_id).send(acsp.encode_admin_command(body.command))
    return {"sent": True}


@router.websocket("/{server_id}/live")
async def live(websocket: WebSocket, server_id: int) -> None:
    """Streams new ACSP events (session/chat/car updates/laps) as JSON frames."""
    await websocket.accept()
    inst = supervisor.get(server_id)
    if not inst or not inst.acsp:
        await websocket.close(code=4409, reason="server not running or ACSP not connected")
        return
    sent = inst.acsp.n_events
    try:
        while True:
            total = inst.acsp.n_events
            events = list(inst.acsp.events)
            for event in events[max(0, len(events) - (total - sent)):]:
                await websocket.send_json(event)
            sent = total
            await asyncio.sleep(0.2)
    except WebSocketDisconnect:
        pass


# --- lifecycle: adapters over app/services/server_service.py -----------------

@contextmanager
def _http():
    """The service refuses with ServerError; the routes answer with the same status and detail they always did."""
    try:
        yield
    except ServerError as e:
        raise HTTPException(e.status, e.detail) from e


async def apply_to_server(sess: SessionDep, s: Server, body: SessionIn, held: bool = False) -> AppliedOut:
    with _http():
        from app import hotleague   # late: league imports the session schemas
        result = await hotleague.apply(sess, s, body, held)
    if result.start_error:   # same status as ever; the message now says the configuration WAS saved
        raise HTTPException(result.start_error.status, "configuración guardada, arranque fallido: " + result.start_error.detail)
    return AppliedOut(**_out(s).model_dump(), restarted=result.restarted)


@router.post("/{server_id}/apply", response_model=AppliedOut)
async def apply_session(server_id: int, body: SessionIn, sess: SessionDep) -> AppliedOut:
    """Build server_cfg + entry list from the form, save them, and (optionally) restart the server with them."""
    return await apply_to_server(sess, _get(sess, server_id), body)


@router.post("/{server_id}/start")
async def start_server(server_id: int, sess: SessionDep) -> dict:
    from app import hotleague
    s = _get(sess, server_id)
    with _http():
        if not ((inst := supervisor.get(server_id)) and inst.running) and await hotleague.start(sess, s):
            return {"running": True, "pid": supervisor.get(server_id).pid}
        return await server_service.start(sess, server_id)


@router.post("/{server_id}/stop")
async def stop_server(server_id: int, sess: SessionDep, force: bool = False) -> dict:
    _get(sess, server_id)
    if not force and unsaved_race_finish(Path(settings.data_dir) / "instances" / str(server_id) / "results", time.time()):
        from app.racecontrol import stop_after_save   # (racecontrol imports this module)
        if stop_after_save(server_id):
            return {"running": True, "stopping_after_result": True}   # the field is still finishing: it stops by itself once the result is written
        raise HTTPException(409, "the race result is not saved yet and nothing is closing the race: stop with ?force=true to lose it")
    await server_service.stop(server_id)
    from app import hotleague
    hotleague.close(sess, server_id)
    return {"running": False}
