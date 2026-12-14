"""ACSP UDP plugin protocol: parse acServer live events, send admin commands.

Reference: Kunos acServer UDP plugin interface (stable since AC 1.x). Strings
are length-prefixed (1 byte char count) with each character widened to 4
bytes — the server serializes its wchar_t buffers naively over the wire.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import secrets
import struct
import time
import unicodedata
import urllib.request
from collections import deque

from app import appnotice, csp, metrics
from app.config import settings
from app.live.board import LiveBoard
from app.live import trackshape
from app.live.gearing import Gearing
from app.live.shadow import Shadow
from app.live.field import Field
from app.live.tracklen import TrackLength, lookup, oval_known, store_detected

log = logging.getLogger("acmanager.acsp")

TELEMETRY_TTL = 2.0  # s a sample stays in the live map after the app stops sending
TELEMETRY_MIN_INTERVAL = 0.05  # s; the app sends ~8 Hz

# server -> plugin (events)
NEW_SESSION = 50
NEW_CONNECTION = 51
CONNECTION_CLOSED = 52
CAR_UPDATE = 53
CAR_INFO = 54
END_SESSION = 55
VERSION = 56
CHAT = 57
CLIENT_LOADED = 58
SESSION_INFO = 59
ERROR = 60
LAP_COMPLETED = 73
CLIENT_EVENT = 130

# plugin -> server (commands)
REALTIMEPOS_INTERVAL = 200
GET_CAR_INFO = 201
SEND_CHAT = 202
BROADCAST_CHAT = 203
GET_SESSION_INFO = 204
SET_SESSION_INFO = 205
KICK_USER = 206
NEXT_SESSION = 207
RESTART_SESSION = 208
ADMIN_COMMAND = 209

COLLISION_WITH_CAR = 10
COLLISION_WITH_ENV = 11


SESSION_LAPS_MAX = 20000   # laps kept per session: 30 cars x 600 laps; a longer session simply stops adding (the result the manager would write is for a race, never this long)
TRAIL = 50  # position samples kept per car (~10 s at the 5 Hz asked for)
GRID_STILL_KMH = 1.0   # a car under this speed while a race waits for its lights stands in its grid box
ANCHOR_KMH, ANCHOR_SAME_M, ANCHOR_MAX = 2.0, 3.0, 128   # a joining car standing under 2 km/h is in its box; boxes 3 m apart are the same one; at most 128 per track
SWEEP_S = 10  # s between the questions "who is in this slot?" to the cars we think are connected (see `sweep`)
POS_INTERVAL_MS = 200  # car positions to ask the server for (5 Hz is plenty for a map)


def _read_string(buf: bytes, pos: int) -> tuple[str, int]:
    n = buf[pos]
    pos += 1
    return bytes(buf[pos : pos + n * 4 : 4]).decode("latin-1"), pos + n * 4


def _read_sstring(buf: bytes, pos: int) -> tuple[str, int]:
    """acServer's 1-byte-per-char strings (track, session name, car model/skin, weather)."""
    n = buf[pos]
    return bytes(buf[pos + 1 : pos + 1 + n]).decode("latin-1"), pos + 1 + n


def _write_string(s: str) -> bytes:
    data = s.encode("latin-1", errors="replace")
    return bytes([len(data)]) + b"".join(bytes([b, 0, 0, 0]) for b in data)


def _read_session_info(buf: bytes, pos: int) -> tuple[dict, int]:
    version, session_index, current_session_index, session_count = struct.unpack_from(
        "<4B", buf, pos
    )
    pos += 4
    server_name, pos = _read_string(buf, pos)
    track, pos = _read_sstring(buf, pos)
    track = csp.clean_track(track)   # (a server that requires a minimum CSP build names its track «csp/<build>/../<track>»)
    track_config, pos = _read_sstring(buf, pos)
    name, pos = _read_sstring(buf, pos)
    (session_type,) = struct.unpack_from("<B", buf, pos)
    pos += 1
    time_min, laps, wait_time = struct.unpack_from("<3H", buf, pos)
    pos += 6
    ambient_temp, road_temp = struct.unpack_from("<2B", buf, pos)
    pos += 2
    weather, pos = _read_sstring(buf, pos)
    (elapsed_ms,) = struct.unpack_from("<i", buf, pos)
    pos += 4
    return {
        "version": version,
        "session_index": session_index,
        "current_session_index": current_session_index,
        "session_count": session_count,
        "server_name": server_name,
        "track": track,
        "track_config": track_config,
        "name": name,
        "session_type": session_type,
        "time_min": time_min,
        "laps": laps,
        "wait_time": wait_time,
        "ambient_temp": ambient_temp,
        "road_temp": road_temp,
        "weather": weather,
        "elapsed_ms": elapsed_ms,
    }, pos


def _read_connection(buf: bytes, pos: int) -> tuple[dict, int]:
    driver_name, pos = _read_string(buf, pos)
    driver_guid, pos = _read_string(buf, pos)
    car_id = buf[pos]
    pos += 1
    car_model, pos = _read_sstring(buf, pos)
    car_skin, pos = _read_sstring(buf, pos)
    return {
        "car_id": car_id,
        "driver_name": driver_name,
        "driver_guid": driver_guid,
        "car_model": car_model,
        "car_skin": car_skin,
    }, pos


def _read_car_info(buf: bytes, pos: int) -> tuple[dict, int]:
    car_id, is_connected = struct.unpack_from("<2B", buf, pos)
    pos += 2
    car_model, pos = _read_string(buf, pos)
    car_skin, pos = _read_string(buf, pos)
    driver_name, pos = _read_string(buf, pos)
    driver_team, pos = _read_string(buf, pos)
    driver_guid, pos = _read_string(buf, pos)
    return {
        "car_id": car_id,
        "is_connected": bool(is_connected),
        "car_model": car_model,
        "car_skin": car_skin,
        "driver_name": driver_name,
        "driver_team": driver_team,
        "driver_guid": driver_guid,
    }, pos


def _read_car_update(buf: bytes, pos: int) -> tuple[dict, int]:
    car_id = buf[pos]
    pos += 1
    x, y, z, vx, vy, vz = struct.unpack_from("<6f", buf, pos)
    pos += 24
    # acServer 1.x sends gear as ONE byte (33-byte datagram, captured from a real server); a 34-byte one with a 2-byte gear is what this parser
    # used to demand, which made every real position packet fail and get dropped (the live map and the stewards saw no positions)
    if len(buf) - pos >= 8:
        gear, rpm = struct.unpack_from("<2H", buf, pos)
        pos += 4
    else:
        gear, rpm = buf[pos], struct.unpack_from("<H", buf, pos + 1)[0]
        pos += 3
    (spline_pos,) = struct.unpack_from("<f", buf, pos)
    pos += 4
    return {
        "car_id": car_id,
        "pos": [x, y, z],
        "velocity": [vx, vy, vz],
        "gear": gear,
        "rpm": rpm,
        "spline_pos": spline_pos,
    }, pos


def _read_lap_completed(buf: bytes, pos: int) -> tuple[dict, int]:
    car_id = buf[pos]
    pos += 1
    (laptime_ms,) = struct.unpack_from("<I", buf, pos)
    pos += 4
    cuts = buf[pos]
    pos += 1
    cars_count = buf[pos]
    pos += 1
    leaderboard = []
    for _ in range(cars_count):
        cid, lt, laps, completed = struct.unpack_from("<BIHB", buf, pos)
        pos += 8
        leaderboard.append(
            {"car_id": cid, "laptime_ms": lt, "laps": laps, "has_completed": bool(completed)}
        )
    grip_level = None
    if pos + 4 <= len(buf):
        (grip_level,) = struct.unpack_from("<f", buf, pos)
        pos += 4
    return {
        "car_id": car_id,
        "laptime_ms": laptime_ms,
        "cuts": cuts,
        "leaderboard": leaderboard,
        "grip_level": grip_level,
    }, pos


def _read_client_event(buf: bytes, pos: int) -> tuple[dict, int]:
    event_type = buf[pos]
    pos += 1
    car_id = buf[pos]
    pos += 1
    other_car_id = None
    if event_type == COLLISION_WITH_CAR:
        other_car_id = buf[pos]
        pos += 1
    (speed,) = struct.unpack_from("<f", buf, pos)
    pos += 4
    world_pos = list(struct.unpack_from("<3f", buf, pos))
    pos += 12
    rel_pos = list(struct.unpack_from("<3f", buf, pos))
    pos += 12
    return {
        "event_type": event_type,
        "car_id": car_id,
        "other_car_id": other_car_id,
        "speed": speed,
        "world_pos": world_pos,
        "rel_pos": rel_pos,
    }, pos


def parse(buf: bytes) -> dict:
    """Decode one ACSP UDP datagram from acServer into an event dict."""
    packet_id, pos = buf[0], 1
    if packet_id == NEW_SESSION:
        data, _ = _read_session_info(buf, pos)
        return {"type": "new_session", **data}
    if packet_id == SESSION_INFO:
        data, _ = _read_session_info(buf, pos)
        return {"type": "session_info", **data}
    if packet_id == NEW_CONNECTION:
        data, _ = _read_connection(buf, pos)
        return {"type": "new_connection", **data}
    if packet_id == CONNECTION_CLOSED:
        data, _ = _read_connection(buf, pos)
        return {"type": "connection_closed", **data}
    if packet_id == CAR_UPDATE:
        data, _ = _read_car_update(buf, pos)
        return {"type": "car_update", **data}
    if packet_id == CAR_INFO:
        data, _ = _read_car_info(buf, pos)
        return {"type": "car_info", **data}
    if packet_id == END_SESSION:
        filename, _ = _read_string(buf, pos)
        return {"type": "end_session", "filename": filename}
    if packet_id == VERSION:
        return {"type": "version", "version": buf[pos]}
    if packet_id == CHAT:
        car_id = buf[pos]
        message, _ = _read_string(buf, pos + 1)
        return {"type": "chat", "car_id": car_id, "message": message}
    if packet_id == CLIENT_LOADED:
        return {"type": "client_loaded", "car_id": buf[pos]}
    if packet_id == ERROR:
        message, _ = _read_string(buf, pos)
        return {"type": "error", "message": message}
    if packet_id == LAP_COMPLETED:
        data, _ = _read_lap_completed(buf, pos)
        return {"type": "lap_completed", **data}
    if packet_id == CLIENT_EVENT:
        data, _ = _read_client_event(buf, pos)
        return {"type": "client_event", **data}
    return {"type": "unknown", "packet_id": packet_id}


def _cmd(packet_id: int, *parts: bytes) -> bytes:
    return bytes([packet_id]) + b"".join(parts)


def _latin(text: str) -> str:
    """The chat is Latin-1: a letter outside it loses its accent (Š -> S) instead of arriving as «?»."""
    return "".join(c if ord(c) < 256 else unicodedata.normalize("NFKD", c).encode("ascii", "ignore").decode() for c in text)


def encode_send_chat(car_id: int, message: str) -> bytes:
    return _cmd(SEND_CHAT, bytes([car_id]), _write_string(message))


def encode_broadcast_chat(message: str) -> bytes:
    return _cmd(BROADCAST_CHAT, _write_string(message))


def encode_kick_user(car_id: int) -> bytes:
    return _cmd(KICK_USER, bytes([car_id]))


def encode_next_session() -> bytes:
    return _cmd(NEXT_SESSION)


def encode_restart_session() -> bytes:
    return _cmd(RESTART_SESSION)


def encode_admin_command(command: str) -> bytes:
    return _cmd(ADMIN_COMMAND, _write_string(command))


def encode_get_session_info(index: int = -1) -> bytes:
    return _cmd(GET_SESSION_INFO, struct.pack("<h", index))


def encode_set_session_info(index: int, name: str, session_type: int, laps: int, time_min: int, wait_s: int) -> bytes:
    """Redefine session `index`: name, type (1 practice, 2 qualify, 3 race), laps, length in MINUTES (checked against a running server: the time left
    of the session being played is this length minus what has elapsed) and the pre-race wait in seconds."""
    return _cmd(SET_SESSION_INFO, bytes([index]), _write_string(name), bytes([session_type]), struct.pack("<3I", laps, time_min, wait_s))


def encode_get_car_info(car_id: int) -> bytes:
    return _cmd(GET_CAR_INFO, bytes([car_id]))


def encode_realtime_pos_interval(interval_ms: int) -> bytes:
    return _cmd(REALTIMEPOS_INTERVAL, struct.pack("<H", interval_ms))


STATE_WORD = "HLHSTATE:"   # a shared car's fuel and damage: «fuel:b0,b1,b2,b3:engine:km0,km1,km2,km3», both ways
NAME_WORD = "HLHNAME:"   # endurance: what the others must read on a shared car («<team> <initials>»); the driver's script sets it (CSP physics.setDriverName)
WHO_WORD, WHO_OK = "HLHWHO:", "HLHWHOOK:"   # endurance: who is at the wheel of a shared car (Hot Lap Hosting's own words, the same on every installation)
CLAIM_PAUSE = 15.0   # s between two answers to the same car's OPRHELLO


def _claim_post(guid: str, code: str) -> bool:
    """Tell the website (blocking: run it in a thread) that `code` may be redeemed for `guid`'s telemetry token. False on any failure."""
    from app.config import settings   # (late, like the others here)
    req = urllib.request.Request(settings.claim_url, data=json.dumps({"guid": guid, "code": code}).encode(), method="POST",
                                 headers={"Authorization": "Bearer " + settings.claim_secret, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status == 204
    except OSError:   # (URLError and HTTPError are OSErrors; a refusal is as good as an outage here)
        return False


def _big_rcvbuf(sock) -> int:
    """A stall of the event loop must not drop the server's datagrams (laps, pits, contacts): ask for 4 MB (the kernel caps it at rmem_max unless we may force it). -> the size it gave."""
    import socket
    if sock is None:
        return 0
    for opt in (getattr(socket, "SO_RCVBUFFORCE", None), socket.SO_RCVBUF):
        try:
            if opt is not None:
                sock.setsockopt(socket.SOL_SOCKET, opt, 4 << 20)
                break
        except OSError:
            continue
    return sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)


class ACSPClient(asyncio.DatagramProtocol):
    """One UDP endpoint per running server: parses events, sends commands.

    Keeps a ring buffer of raw events (for the live WS feed) plus the latest
    session info and per-car snapshot (for live-map/timing GET endpoints).
    """

    def __init__(self, server_id: int, max_events: int = 1000) -> None:
        self.server_id = server_id
        self.restore_when_session_changes: tuple[int, bytes] | None = None  # (session index, its original SET_SESSION_INFO): see app/timeline.py
        self.grid_task: asyncio.Task | None = None   # the guard that writes the director's grid into the times before a race (app/gridtimes.py)
        self.knockout_lock = asyncio.Lock()          # the knockout's database writes of this server go one after the other (app/knockoutlive.py)
        self.waits_lock = asyncio.Lock()             # the waits of two sessions are written one after the other
        self.waits_idx: int | None = None            # the session index whose end-of-session waits were written (app/sessionpatch.py)
        self.grid_last: dict | None = None           # the last plan written (so the log says it once)
        self.grid_key: tuple | None = None           # (session index, time_min, type) the guard was armed for
        self.session_types: dict[int, int] = {}      # session index -> its type, from every description acServer gave (the guard asks what comes next)
        self.keep_off = False  # a new set-up was applied to this running server: its practice is no longer the one to keep (app/services/server_service.apply)
        self.on_client_loaded = None  # callable(car_id) or None: a car finished loading (app/live/cspweather.py greets it with the current weather)
        self.car_slots = 0  # > 0 only when re-attached to a server that was already running (see connect)
        self.events: deque[dict] = deque(maxlen=max_events)
        self.n_events = 0  # total ever appended; the deque forgets old ones, /live needs a cursor
        self.cars: dict[int, dict] = {}
        self.pit_anchors: list[tuple[float, float, float]] = []   # where cars stood when they appeared (joined): their pit boxes, for this track (a car standing there later is in the pits, not stopped on the track)
        self._anchor_track: tuple | None = None
        self._anchor_pending: dict[int, float] = {}   # car -> when it joined, for the cars whose first standing position is not known yet
        self.trail: dict[int, deque] = {}  # car_id -> last TRAIL (time, pos, velocity) samples: a contact is reported 1.5-2.5 s late, app/stewards looks back in here
        self.telemetry: dict[int, dict] = {}  # car_id -> in-game app sample (own car, ~8 Hz)
        self.session: dict = {}
        self.run_release: dict[str, float] = {}   # guid -> the unix time its single run is let out (app/singlerunlive.py); one per session, kept in memory
        self.grid_boxes: dict[str, tuple[float, float, float]] = {}   # driver guid -> (x, y, z) where the car stood still while the race waited for its lights: its own grid box (an F1 start judges the return to it)
        self.grid_pit_start: set[str] = set()   # driver guids that start from the pits after the F1 formation (not in place in time, or in the pits): their hub sends them there before the lights
        self.grid_restart_pending: tuple[int, float] | None = None   # (session index, deadline) of the RESTART_SESSION the manager sent after an F1 formation: a NEW_SESSION of that index before the deadline is the real start, not a new race (no new formation, the boxes are kept); anything else forgets it
        self.rolling_pending = False   # the race asked for a rolling start and its pace car was not connected at the NEW_SESSION: tried again until the lights (app/racecontrol.py pace_car_check)
        self.session_t0 = 0.0   # wall clock of the start of the session being played (from `elapsed_ms`), to know when a timed race is over
        self.session_started = 0.0   # when the manager saw this session BEGIN (its NEW_SESSION): `session_t0` is the green flag of a race, which comes after the wait and so lies in the future during it
        self.winner_done = False   # the winner of this race has been announced
        self.session_laps: list[dict] = []   # every lap of the session being played, as it arrived (app/racesave.py writes the result from it when acServer cannot); `completed` is acServer's own has_completed for that car at that crossing
        self.last_lap_shown = False   # the white flag of this race has been shown (app/racecontrol.py plain_white_tick / plain_winner)
        self.info_at = 0.0   # when acServer last told us ITS session clock (SESSION_INFO), and what it said (`info_elapsed_ms`): the white flag of a timed race is shown from THAT word, never extrapolated
        self.info_elapsed_ms = 0
        self.info_ask = 0.0   # when we last asked it
        self.first_done_at = 0.0   # when the first car of this race was marked completed by acServer while the leader had not been (the winner's fallback wait, app/racecontrol.py plain_finish_tick)
        self.finish_grace_s = 0.0   # how long to wait for the leader
        self.done_ids: list[int] = []   # the cars acServer marked completed, in its order, as of the last lap event
        self.finish_flag_pending = False   # the winner was named under a caution: the chequered flag waits for the green
        self.board = LiveBoard()  # live timing table, read by app.live.acsm
        self.endurance_rules: dict | None = None   # Server.session["endurance"] (max_stint_min...): the reminders to pit and the report read it (app/endurance.py); replaced on apply
        self.slot_teams: dict[int, str] = {}   # {shared car: its team}; replaced on apply
        self._stint_sent: set = set()   # the reminders already sent (each one goes once per driver's run)
        self.field = Field()  # where every car is along the track (laps + spline, unwrapped): the caution procedures read it, app/live/caution.py
        self.gearing = Gearing(server_id)   # each car's speed per 1000 rpm per gear against its model's (app/live/gearing.py): another gearing than the fixed setup's shows
        self.shadow = Shadow(server_id)   # anti-cheat shadow mode (app/live/shadow.py): lap clock against ours, position jumps and freezes, the black box; shown at /admin/setup, never acted on
        self.tracer = trackshape.Tracer()  # each car's line in the lap it drives: the quickest clean one draws the track and finds its corners (app/live/trackshape.py)
        self.oval = False          # the layout being raced is an oval (the admin's word, its tags, or the shape of the laps): no danger warning there
        self._oval_known = False   # something has said so (False: still a road layout until the laps show otherwise)
        self.length = TrackLength()  # the track's length in metres (the blue flag and the danger warning say HOW FAR): from ui_track.json or estimated from the cars, app/live/tracklen.py
        self._length_logged: float | None = None
        self.transport: asyncio.DatagramTransport | None = None
        self._hello: asyncio.Task | None = None
        self._sweep: asyncio.Task | None = None
        self._asked: dict[int, str] = {}   # car_id -> the GUID that sat in the slot when `sweep` asked about it (an empty answer only closes THAT driver)
        self._claim_last: dict[int, float] = {}  # car_id -> monotonic time of the last automatic-token request answered (see `_claim_issue`)
        self._claim_tasks: set[asyncio.Task] = set()
        self._gen: dict[int, int] = {}   # car_id -> a number that changes every time the car's driver connects or leaves: an answer prepared for one connection is dropped if it changed
        self._who_last: dict[int, float] = {}   # car_id -> monotonic time of the last HLHWHO taken from that car
        self.long_pit: dict[int, dict] = {}   # endurance long pit (app/longpit.py)
        self.lap_tracker, self.lap_credits = None, []   # the lap a driver swap loses (app/lapcredit.py)
        self._name_sent: dict[int, tuple[int, str]] = {}   # car_id -> (connection, name) of the last HLHNAME: the script asks again every minute, the name is said once
        self._who_times: list[float] = []   # monotonic times of the HLHWHO taken (all cars): a global ceiling
        self._raced: set[int] | None = None   # the cars that are in the race (late join)
        self._state_by: dict[int, str] = {}   # car_id -> the driver whose car `_car_state` is
        self._car_state: dict[int, str] = {}   # car_id -> what the last driver's script said of a shared car (endurance), validated
        self._state_gen: dict[int, int] = {}   # car_id -> the connection (_gen) that already got it: only that one is listened to
        self._state_last: dict[int, float] = {}
        self._who_missing: set = set()   # (car, stint start) already told that the hub is missing
        self._anticheat_snap = 0.0

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            event = parse(data)
        except (IndexError, struct.error):
            return
        self._apply(event)
        self._push(event)

    def _push(self, event: dict) -> None:
        self.events.append(event)
        self.n_events += 1

    def _keep_shape(self, trace: list, info: dict) -> None:
        """A finished lap's line (app/live/trackshape.py): a clean one may draw the layout. The database work runs off the event loop."""
        if info["cuts"]:
            return
        args = (self.session.get("track"), self.session.get("track_config"), info["ms"], trace)
        try:
            asyncio.get_running_loop().run_in_executor(None, trackshape.submit, *args)
        except RuntimeError:   # no loop (a test feeding events by hand)
            trackshape.submit(*args)

    def _learn_anchor(self, event: dict) -> None:
        """The first packet of a car that joined: standing still, it is in its pit box. Not while a race waits for its lights (a car may stand on the grid then)."""
        v, p = event.get("velocity") or (), event.get("pos") or ()
        if len(v) < 3 or len(p) < 3:
            return
        joined = self._anchor_pending.pop(event["car_id"])
        if (self.session or {}).get("session_type") == 3 and joined < self.session_t0 + 5:
            return   # (a car that joined a race before its lights may be standing on its grid slot: only a later joiner, who appears in its box, teaches one)
        if math.hypot(v[0], v[2]) * 3.6 >= ANCHOR_KMH:
            return
        if len(self.pit_anchors) < ANCHOR_MAX and not self.in_box(p, ANCHOR_SAME_M):
            self.pit_anchors.append((p[0], p[1], p[2]))

    def _learn_grid_box(self, event: dict) -> None:
        """While a race waits for its lights every car stands in its own grid box: the last still position before the lights is that driver's box (only an F1 start uses it)."""
        if (self.session or {}).get("session_type") != 3 or time.time() >= self.session_t0:
            return
        v, p = event.get("velocity") or (), event.get("pos") or ()
        guid = (self.cars.get(event["car_id"]) or {}).get("driver_guid")
        if guid and len(v) >= 3 and len(p) >= 3 and math.hypot(v[0], v[2]) * 3.6 < GRID_STILL_KMH:
            self.grid_boxes[str(guid)] = (p[0], p[1], p[2])

    def in_box(self, pos, radius: float) -> bool:
        """Is this position within `radius` metres of a pit box seen this track?"""
        return bool(pos) and len(pos) >= 3 and radius > 0 and any(math.dist(pos[:3], a) <= radius for a in self.pit_anchors)

    def _apply(self, event: dict) -> None:
        t = event["type"]
        if t == "car_info" and not event["is_connected"] and (old := self.cars.get(event["car_id"])) and self._asked.pop(event["car_id"], None) == old.get("driver_guid"):
            # acServer let him go without a CONNECTION_CLOSED (a kick for a wrong checksum): the question of `sweep` found the slot empty, so it is the same as if it had said so
            # (only if the one who is there now is the one we asked about: a late answer must not close a driver who has just taken the slot)
            event = {**old, "type": "connection_closed"}
            t = "connection_closed"
        if t == "client_event" and event.get("event_type") == COLLISION_WITH_CAR and event.get("other_car_id") is not None:
            from app.stewards.detectors import closing_kmh   # (late, like the others)
            event["rel_kmh"] = closing_kmh(self.trail.get(event["car_id"], ()), self.trail.get(event["other_car_id"], ()), event.get("world_pos") or [0.0, 0.0, 0.0])
        self.board.apply(event)
        self._record(event)
        if self.board.shared:
            from app import lapcredit   # (late: it needs gridtimes, which needs this module)
            try:
                lapcredit.on_event(self, event)
            except Exception:
                log.exception("lap credit")
            from app import longpit
            try:
                longpit.on_event(self, event)
            except Exception:
                log.exception("long pit")
        if t in ("new_session", "session_info"):
            if event.get("session_index") is not None and event.get("session_type") is not None:
                self.session_types[event["session_index"]] = event["session_type"]
            if t == "new_session":
                self.shadow.new_session()
                self._raced = set(self.cars) if event.get("session_type") == 3 else None   # (late join: only a race whose start we saw)
                self._car_state.clear()   # (a new session is a new car)
                from app import setupcheck
                setupcheck.forget_team(self.server_id)
                self._state_gen.clear()
                from app import anticheat_action
                anticheat_action.new_session(self.server_id)
            from app import supervisor   # late: supervisor owns this client and the applied preset snapshot
            from app.live.racecontrol import _lock, state_of
            inst = supervisor.get(self.server_id)
            race = t == "new_session" and event.get("session_type") == 3
            nascar = getattr(inst, "nascar_config", None) if race else None
            rolling = race and nascar is None and getattr(inst, "rolling", None) in ("nascar", "f1")   # (a race that is not NASCAR but asks for a rolling start)
            restarted = False
            with _lock:
                if t == "session_info":
                    if event.get("session_index", event.get("current_session_index")) == event.get("current_session_index"):   # (only the description of the CURRENT session: the answer about another one, e.g. to the redefinition of session 0 the timeline makes when a race starts, must not turn the race into a practice)
                        self.session.update(event)
                        self.session_t0 = time.time() - (event.get("elapsed_ms") or 0) / 1000
                        self.info_at, self.info_elapsed_ms = time.time(), event.get("elapsed_ms") or 0
                else:
                    self.session = event
                    self.rolling_pending = False   # (a rolling start this race wanted but could not begin: set below)
                    want, self.grid_restart_pending = self.grid_restart_pending, None   # (the NEW_SESSION of our own RESTART_SESSION after an F1 formation: the real start; a lost restart never claims a later session)
                    restarted = bool(want and event.get("session_index") == want[0] and time.time() <= want[1])
                    if not restarted:
                        self.grid_boxes, self.grid_pit_start = {}, set()
                    for car in self.cars.values():   # (the speed and place of the session that ended are not this one's: a restarted race must not see its grid as cars that were racing)
                        car.pop("velocity", None); car.pop("pos", None)
                    if (key := (event.get("track"), event.get("track_config"))) != self._anchor_track:
                        self._anchor_track, self.pit_anchors = key, []
                    self.run_release = {}   # single-run qualifying: the release times of this session (app/singlerunlive.py)
                    self.session_t0 = time.time() - (event.get("elapsed_ms") or 0) / 1000
                    self.field.clear()
                    self.tracer.clear()
                    self.length.reset()
                    self.oval, self._oval_known = False, False
                    self._length_logged = None
                    self._look_up_length(event.get("track"), event.get("track_config") or None)
                    self.winner_done = False
                    self.session_laps = []
                    self.session_started = time.time()
                    self.last_lap_shown = False
                    self.info_at, self.info_elapsed_ms, self.first_done_at, self.finish_grace_s, self.done_ids, self.finish_flag_pending = 0.0, 0, 0.0, 0.0, [], False   # (the answers and the finish of the session that ended are not this one's)
                rc = state_of(self.server_id, True, self.session, create=nascar is not None or rolling)
                if restarted:
                    log.info("server %s: the race restarted after its F1 formation: the real start (no new formation)", self.server_id)
                if nascar is not None:
                    try:
                        rc.configure_nascar(nascar["total"], None, tuple(nascar["shares"]) if nascar.get("shares") is not None else None)
                    except (ValueError, OverflowError) as e:
                        log.warning("NASCAR preset could not arm server %s: %s", self.server_id, e)
                    else:
                        if not restarted:
                            from app.racecontrol import rolling_start
                            self.rolling_pending = not rolling_start(rc, self.cars) and rc.pace_car is None   # (only for a missing pace car: pace_car_check starts it if he connects before the lights)
                elif rolling and rc is not None and not restarted:
                    from app.racecontrol import rolling_start
                    self.rolling_pending = not rolling_start(rc, self.cars) and rc.pace_car is None
            if event.get("session_type") != 1 and (t == "new_session" or self.board.has_kept()):   # qualify / race (also when found already running): what the practice kept is over
                from app import practicekeep
                practicekeep.clear(self.server_id)
                self.board.drop_kept()
            if event.get("session_type") == 2:
                self._kick_qualy_banned(list(self.cars.values()))
            from app import timeline   # (late: timeline needs this module's encoders)
            timeline.on_session_event(self.server_id, event)
            from app import gridtimes   # (late, like timeline: the director's grid order is written into the last seconds of the session before a race)
            gridtimes.on_session(self, event, t == "new_session")
            from app import sessionpatch   # (and the waits of this session's step)
            sessionpatch.on_session(self, event, t == "new_session")
            from app import knockoutlive   # (and the knockout qualifying: Q1 begins a cycle, a race ends it)
            knockoutlive.on_session(self, event, t == "new_session")
            if t == "new_session" and self.restore_when_session_changes and event["session_index"] != self.restore_when_session_changes[0]:
                self.send(self.restore_when_session_changes[1])   # the shortened session is over: its original length again
                self.restore_when_session_changes = None
        elif t == "lap_completed":
            mine0 = next((r for r in event["leaderboard"] if r["car_id"] == event["car_id"]), None)
            self.shadow.observe_lap(event["car_id"], (self.cars.get(event["car_id"]) or {}).get("driver_guid"), event["laptime_ms"], mine0["laps"] if mine0 else None)
            for row in event["leaderboard"]:
                cid, laps = row["car_id"], row["laps"]
                self.field.completed_laps[cid] = max(laps, self.field.completed_laps.get(cid, laps))
            mine = next((r for r in event["leaderboard"] if r["car_id"] == event["car_id"]), None)
            keep = len(self.session_laps) < SESSION_LAPS_MAX or bool(mine and mine.get("has_completed") and not any(x["completed"] and x["car_id"] == event["car_id"] for x in self.session_laps))   # (past the cap only a car's FIRST finish is kept: without it the race could never be saved, and a car that goes on lapping adds nothing)
            if keep and (who := self.board._by_car(event["car_id"])):   # (a car nobody is known to drive has no result to give)
                self.session_laps.append({"car_id": event["car_id"], "guid": who.guid, "name": who.name, "model": who.model, "ms": event["laptime_ms"], "cuts": event.get("cuts") or 0,
                                          "at": time.time(), "laps": mine["laps"] if mine else None, "completed": bool(mine and mine.get("has_completed"))})
            if (self.session or {}).get("session_type") == 1 and not self.keep_off:   # the practice is kept across an idle stop (app/practicekeep.py)
                from app import practicekeep
                practicekeep.save(self.server_id, self.board, event.get("grip_level"))
            if (rec := self.board._by_car(event["car_id"])) and rec.guid:   # the best valid laps of the track, from any session (app/records.py)
                from app import records
                records.submit(self.session.get("track"), self.session.get("track_config"), rec.model, rec.guid, rec.name, event["laptime_ms"], event.get("cuts") or 0, rec.last_splits)
            if (lap := self.tracer.lap_done(event["car_id"], {"ms": event["laptime_ms"], "cuts": event.get("cuts") or 0}, time.monotonic())):
                self._keep_shape(*lap)
            from app.live.racecontrol import on_lap, state_of
            from app.racecontrol import nascar_actions  # adapter owns ACSP I/O, like timeline above
            rc0 = state_of(self.server_id, True, self.session)
            pace = rc0.pace_car if rc0 else None   # (the pace car runs laps too: it is not the leader of anything)
            leader_laps = max((row["laps"] for row in event["leaderboard"] if row["car_id"] != pace), default=0)
            rc, actions = on_lap(self.server_id, leader_laps, event["car_id"])
            rcb = state_of(self.server_id, True, self.session, create=(self.session or {}).get("session_type") == 3)   # (a race always has its state: the blue flag needs the pace)
            if rcb:   # the pace of the blue flag: this lap, before the pit marker closes
                rcb.lap_done(event["car_id"], event["laptime_ms"], event.get("cuts") or 0, next((r["laps"] for r in event["leaderboard"] if r["car_id"] == event["car_id"]), 0), time.time(), str((self.cars.get(event["car_id"]) or {}).get("driver_guid") or ""))
            from app.live.racecontrol import on_cuts
            on_cuts(self.server_id, self.session, event["car_id"], event.get("cuts") or 0, False)   # Always close the lap pit marker, including laps without server cuts.
            if actions:
                nascar_actions(self.server_id, rc, actions, event["car_id"])
            if not (rc and rc.nascar):
                from app.racecontrol import plain_winner
                plain_winner(self, event)   # (any other race: the first car to finish is the winner too)
            if rc and (rc.pace_car_in or rc.flag in ("vsc", "fcy")):
                from app.racecontrol import auto_green
                auto_green(self.server_id, rc, event["car_id"])
            if rc and (rc.caution or rc.formation):
                from app.racecontrol import auto_caution
                auto_caution(self.server_id, rc, event["car_id"])
        elif t == "end_session":
            from app.racecontrol import claim_stages   # the NASCAR stage order of the race that just ended becomes that result's own
            claim_stages(self.server_id, event["filename"])
            from app.racecontrol import claim_pace
            claim_pace(self.server_id, event["filename"])
            from app.racecontrol import claim_contacts
            claim_contacts(self.server_id, event["filename"], self.board.drivers)
            if self.lap_credits:
                from app import lapcredit
                from app.racecontrol import _results_dir
                lapcredit.file(self.server_id, event["filename"], self.lap_credits, _results_dir(self.server_id))
                self.lap_credits = []
            if self.endurance_rules:   # (the final report of a looping endurance server: the next session wipes the stints)
                from app import endurance
                from app.racecontrol import _results_dir
                endurance.file(self.server_id, event["filename"], self.board, self.endurance_rules, _results_dir(self.server_id), time.time())
            from app import knockoutlive   # (a stage of the knockout qualifying: its file is written down)
            knockoutlive.on_end(self, event["filename"])
        elif t == "new_connection":
            from app import anticheat_action
            self._gen[event["car_id"]] = self._gen.get(event["car_id"], 0) + 1
            self._who_last.pop(event["car_id"], None)   # (the next driver's script speaks as soon as it loads: the pause is per connection)
            anticheat_action.reset_slot(self.server_id, event["car_id"])
            from app import knockoutlive   # (an entrant of Q1, or a late one: app/knockoutlive.py)
            knockoutlive.on_connection(self, str(event.get("driver_guid") or ""), str(event.get("driver_name") or ""))
            self.field.drop(event["car_id"]); self.length.estimator.forget(event["car_id"]); self.tracer.drop(event["car_id"])   # (the slot may be a new driver: they start from their own position)
            self.cars[event["car_id"]] = event
            try:
                self._claim_tasks.add(t_ := asyncio.get_running_loop().create_task(anticheat_action.notice_on_connection(self, event["car_id"], event.get("driver_guid"))))   # (kept so the task is not collected)
                t_.add_done_callback(self._claim_tasks.discard)
            except RuntimeError:
                pass   # (no loop: a synchronous caller, nothing to send to)
            self._anchor_pending[event["car_id"]] = time.time()
            from app import bans   # (late, like timeline above)
            from app.live.racecontrol import state_of
            if bans.is_banned(event["driver_guid"]):
                self.send(encode_kick_user(event["car_id"]))
                metrics.enqueue(self.server_id, "ban_kick", guid=event["driver_guid"], name=event["driver_name"])
            elif (rc := state_of(self.server_id, True, self.session)) and event["driver_guid"] in rc.disqualified:   # disqualified from this race: he does not come back to it
                self.send(encode_kick_user(event["car_id"]))
                metrics.enqueue(self.server_id, "dsq_kick", guid=event["driver_guid"], name=event["driver_name"])
            elif self._too_late(event["car_id"], time.time()):
                self.send(encode_send_chat(event["car_id"], "La inscripción a esta carrera ya cerró / Joining this race has closed"))
                self.send(encode_kick_user(event["car_id"]))
                metrics.enqueue(self.server_id, "late_join_kick", guid=event["driver_guid"], name=event["driver_name"])
            elif (self.session or {}).get("session_type") == 2:
                self._kick_qualy_banned([event])
        elif t == "connection_closed":
            from app import anticheat_action
            anticheat_action.reset_slot(self.server_id, event["car_id"])
            self._gen[event["car_id"]] = self._gen.get(event["car_id"], 0) + 1
            self._who_last.pop(event["car_id"], None)   # (the next driver's script speaks as soon as it loads: the pause is per connection)
            self.cars.pop(event["car_id"], None)
            self.gearing.drop(event["car_id"]); self.shadow.drop(event["car_id"])
            self._anchor_pending.pop(event["car_id"], None)
            from app.live.racecontrol import state_of
            if (rc := state_of(self.server_id, True, self.session)):
                rc.drop_red(event["car_id"])
            self.field.drop(event["car_id"]); self.length.estimator.forget(event["car_id"]); self.tracer.drop(event["car_id"])
        elif t == "client_loaded":
            appnotice.refresh()
            if self.on_client_loaded:
                self.on_client_loaded(event["car_id"])
            self._claim_probe_greet(event["car_id"])
        elif t == "chat" and event["message"].lstrip("\t$ ").startswith(settings.claim_word("HELLO")):
            self._claim_issue(event["car_id"])
        elif t == "chat" and event["message"].lstrip("\t$ ").startswith(appnotice.WORD):
            car_id = event["car_id"]
            driver = (self.cars.get(car_id) or {}).get("driver_guid") or f"{self.server_id}-{car_id}"
            for line in appnotice.notice(driver, event["message"].lstrip("\t$ ")[len(appnotice.WORD):]):
                self.send(encode_send_chat(car_id, line))
        elif t == "chat" and event["message"].lstrip("\t$ ").startswith(STATE_WORD):
            self._state(event["car_id"], event["message"].lstrip("\t$ ")[len(STATE_WORD):])
        elif t == "chat" and event["message"].lstrip("\t$ ").startswith(WHO_WORD):
            self._who(event["car_id"], event["message"].lstrip("\t$ ")[len(WHO_WORD):])
        elif t == "chat" and event["message"].startswith(settings.claim_word("PROBE")) and self._claim_probe_on():
            log.info("claim probe: server %s saw chat from car %s (slot stamped by acServer): %r", self.server_id, event["car_id"], event["message"][:80])
            self._claim_probe_greet(event["car_id"])   # the script listens now: answer with a private code (the one sent at client_loaded arrives before the script runs)
        elif t == "car_info" and event["is_connected"] and event["driver_guid"]:
            # the answer to GET_CAR_INFO after re-attaching to a running server: someone who joined before us. Not a join (no metric).
            joined = {**event, "type": "new_connection", "answer": True}   # («answer»: not a real connection; the board keeps the state of the same driver still there)
            self.board.apply(joined)
            here = self.board._by_car(event["car_id"])
            if here and event["car_id"] in self.board.shared and here.acsp_guid == event["driver_guid"]:
                joined = {**joined, "driver_guid": here.guid, "driver_name": here.name or joined.get("driver_name")}   # (a shared car: who his script said, not the first Steam ID of the list)
            old = self.cars.get(event["car_id"]) or {}
            self.cars[event["car_id"]] = {**{k: old[k] for k in ("pos", "velocity") if k in old}, **joined}   # (the 10 s sweep asks about every car: its answer must not wipe the position and speed the last update gave, or the slow-car timer restarts each sweep)
            from app import knockoutlive   # (the same as a connection: a manager that came back during Q1 learns who is there)
            knockoutlive.on_connection(self, str(joined["driver_guid"]), str(joined.get("driver_name") or ""))
        elif t == "client_event":
            if event.get("event_type") in (COLLISION_WITH_CAR, COLLISION_WITH_ENV):
                try:
                    cid = event["car_id"]
                    self.shadow.observe_impact(cid, (self.cars.get(cid) or {}).get("driver_guid"))
                except Exception:
                    log.exception("anti-cheat impact observation")
            from app.live.racecontrol import state_of   # (late, like the others)
            rc = state_of(self.server_id, True, self.session)
            if rc:
                rc.contact(time.time(), event["car_id"], event["other_car_id"], event["speed"])
        elif t == "car_update":
            self.cars.setdefault(event["car_id"], {}).update(event)
            self.gearing.observe(event["car_id"], self.cars[event["car_id"]].get("driver_guid"), event.get("gear", 0), event.get("rpm", 0), event.get("velocity"))   # (.get: an update without them is no sample)
            self.shadow.observe_update(event["car_id"], self.cars[event["car_id"]].get("driver_guid"), event.get("pos"), event.get("velocity"), event.get("gear"), event.get("rpm"), event.get("spline_pos"))
            if event["car_id"] in self._anchor_pending:
                self._learn_anchor(event)
            self._learn_grid_box(event)
            d = self.board._by_car(event["car_id"])
            cid, mono = event["car_id"], time.monotonic()
            self.field.update(cid, event["spline_pos"], d.laps if d else None, mono)
            if (p := event.get("pos")) and len(p) >= 3 and (lap := self.tracer.update(cid, event["spline_pos"], p[0], p[2], mono)):
                self._keep_shape(*lap)
            v = event.get("velocity")
            if (self.length.configured is None or not self._oval_known) and v and len(v) >= 3:   # (a configured length needs no estimate; the shape of the laps is read until something has said if the layout is an oval)
                self.length.estimator.observe(cid, self.field.progress[cid], math.sqrt(v[0] ** 2 + v[1] ** 2 + v[2] ** 2), mono, self.field.epoch[cid], self.field.generation.get(cid, 0), math.atan2(v[0], v[2]))
                if not self._oval_known and (shape := self.length.estimator.oval) is not None:
                    self.oval, self._oval_known = shape, True
                    log.info("server %s: the laps say this layout is %s", self.server_id, "an oval" if shape else "a road layout")
                    try:
                        asyncio.get_running_loop().run_in_executor(None, store_detected, self.session.get("track"), self.session.get("track_config") or None, shape)
                    except RuntimeError:
                        pass
                m = self.length.metres()
                if m is not None and self._length_logged is None:
                    self._length_logged = m
                    log.info("track length for server %s: about %.0f m (%s)", self.server_id, m, self.length.source())
            self.trail.setdefault(event["car_id"], deque(maxlen=TRAIL)).append((time.time(), event["pos"], event["velocity"]))
        from app.stewards import engine   # (late: the detectors read this module's constants)
        engine.on_event(self, event)

    def set_oval(self, oval: bool | None) -> None:
        """The admin changed the check of the layout being raced (PUT /content/tracks/.../oval): True / False now; None = nothing says it any more, a road layout until the laps show otherwise."""
        self.oval, self._oval_known = bool(oval), oval is not None

    def _look_up_length(self, track: str | None, config: str | None) -> None:
        """The track's own `ui_track.json`, read OFF the event loop (this runs in the datagram callback, on the loop that receives the UDP: a slow disk must not hold it up). The answer counts only if the
        session is still the one that asked."""
        token = self.session

        def apply(m: float | None, oval: bool | None = None) -> None:
            if self.session is token:
                if oval is not None:   # (the admin's word, the tags or what an earlier session saw: they outrank what the laps of this one may have said first)
                    self.oval, self._oval_known = oval, True
                if m is not None:
                    self.length.configured = m

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:   # no loop (a test, a script): there is nothing to hold up
            apply(lookup(track, config), oval_known(track, config))
            return
        fut = loop.run_in_executor(None, lambda: (lookup(track, config), oval_known(track, config)))

        def done(f: "asyncio.Future[tuple[float | None, bool | None]]") -> None:
            try:
                apply(*f.result())
            except Exception:
                log.exception("server %s: the track length could not be looked up", self.server_id)
        fut.add_done_callback(done)

    def _claim_probe_on(self) -> bool:
        from app.config import settings   # (late, like the others here)
        from app.csp import server_listed
        return server_listed(self.server_id, settings.csp_probe_servers)

    def _claim_probe_greet(self, car_id: int) -> None:
        """TEMPORARY, only on the servers of ACM_CSP_PROBE_SERVERS: answers three questions about the automatic telemetry token before it is built (the token would travel
        by this channel). Sends each car that finishes loading its OWN random code as a hidden chat message to that car alone, and logs it; the probe script
        (static/csp/opr_rc_probe.lua) reports what its client received and sends a chat of its own, which `_apply` logs with the slot acServer stamped on it.
        Compare the logs of two clients: each should have received only its code (private), and the slot of the chat must be the sender's."""
        if not self._claim_probe_on():
            return
        code = f"{self.server_id}-{car_id}-{secrets.token_hex(3)}"
        self.send(encode_send_chat(car_id, "\t\t\t\t$" + settings.claim_word("PROBE:") + code))
        log.info("claim probe: server %s sent code %s to car %s only", self.server_id, code, car_id)

    def _claim_issue(self, car_id: int) -> None:
        """Automatic telemetry token, step 2 (the website's app/telemetry_claim.py explains the whole flow). A driver's script said OPRHELLO in the chat; `car_id` is the number the
        acServer stamped on it, so `self.cars[car_id]["driver_guid"]` is who really is in that car, whatever the script claims. On every server unless ACM_CSP_CLAIM_SERVERS says otherwise (csp.server_listed), at most one
        answer per car every CLAIM_PAUSE s. The website is told {guid, code} first; only when it accepted is the code sent to THAT car alone, and only if the same Steam ID
        still sits in the car (a slot that changed hands meanwhile gets nothing). The code is never logged."""
        from app.config import settings   # (late, like the others here)
        from app.csp import server_listed
        if not server_listed(self.server_id, settings.csp_claim_servers) or not settings.claim_secret:
            return
        guid, now = (self.cars.get(car_id) or {}).get("driver_guid"), time.monotonic()
        if car_id in self.board.shared:   # a shared car: the token goes to who his script said, never to the first Steam ID of the list (and to nobody before it said)
            here = self.board._by_car(car_id)
            guid = here.guid if here and here.verified else None
        if not guid or now - self._claim_last.get(car_id, float("-inf")) < CLAIM_PAUSE:
            return
        self._claim_last[car_id] = now
        code = secrets.token_urlsafe(12)
        task = asyncio.ensure_future(self._claim_deliver(car_id, str(guid), code, self._gen.get(car_id, 0)))
        self._claim_tasks.add(task)
        task.add_done_callback(self._claim_tasks.discard)

    async def _claim_deliver(self, car_id: int, guid: str, code: str, gen: int = 0) -> None:
        if not await asyncio.to_thread(_claim_post, guid, code):
            log.warning("claim: server %s: the website did not take the code for car %s", self.server_id, car_id)
            return
        if self._gen.get(car_id, 0) != gen or str((self.cars.get(car_id) or {}).get("driver_guid")) != guid:   # (the car changed hands while the website answered: the code is for the one who asked)
            return
        self.send(encode_send_chat(car_id, "\t\t\t\t$" + settings.claim_word("CLAIM:") + code))

    WHO_PAUSE, WHO_MAX, WHO_WINDOW = 2.0, 30, 10.0   # s between two HLHWHO of one car, and how many of all cars are taken in WHO_WINDOW s

    def _pit_notice(self, car_id: int, text: str) -> None:
        """An endurance pit reminder: the hub's banner of that car; also in the chat when its script never said who drives (no hub to draw it)."""
        from app.live.racecontrol import state_of
        if rc := state_of(self.server_id, True, self.session, create=True):
            rc.notify(text, "info", to=car_id)
        here = self.board._by_car(car_id)
        if not rc or (here and not here.verified):
            self.send(encode_send_chat(car_id, text))

    def _who(self, car_id: int, rest: str) -> None:
        """Endurance: on a SHARED car acServer says the first Steam ID of the list whoever is in it, so the driver's own script (the hub, `ac.getUserSteamID()`) says «HLHWHO:<steam id>:<name>» in the
        chat. `car_id` is stamped by acServer, so a script can only speak for the car it is in; the board accepts it only if the Steam ID is one of that car's list (`LiveBoard.claim`): a teammate could
        pretend to be another, nobody else. Rate limited per car and overall. Answered with a private «HLHWHOOK:<steam id>» (what makes the script stop asking)."""
        now = time.monotonic()
        if car_id not in self.board.shared or now - self._who_last.get(car_id, float("-inf")) < self.WHO_PAUSE:
            return
        self._who_times = [t for t in self._who_times if now - t < self.WHO_WINDOW]
        if len(self._who_times) >= self.WHO_MAX:
            return
        guid, _, name = rest.partition(":")
        if not (len(guid) == 17 and guid.isascii() and guid.isdigit()):
            return
        self._who_last[car_id] = now
        self._who_times.append(now)
        name = "".join(c for c in name if c.isprintable() and c not in '"\\')[:32].strip()
        if not self.board.claim(car_id, guid, name, time.time()):
            log.info("HLHWHO refused: server %s car %s says %s (not in the list or the car is held by another)", self.server_id, car_id, guid)
            return
        if car := self.cars.get(car_id):
            car["driver_guid"], car["driver_name"] = guid, name or car.get("driver_name")
        gen = self._gen.get(car_id, 0)
        if self._state_gen.get(car_id) != gen:   # (once per connection, and BEFORE the OK: the script reports only after the OK, so it cannot overwrite what is kept with a fresh car)
            self._state_gen[car_id] = gen
            fresh = (self.endurance_rules or {}).get("swap_fresh") and self._state_by.get(car_id) != guid   # (the car is handed over new to ANOTHER driver; his own again is as he left it: reconnecting repairs nothing)
            if fresh:
                self._car_state.pop(car_id, None)   # (what the last one left is gone with the handover, even if this one never reports)
            if kept := self._car_state.get(car_id):
                self.send(encode_send_chat(car_id, "\t\t\t\t$" + STATE_WORD + kept))
        self.send(encode_send_chat(car_id, "\t\t\t\t$" + WHO_OK + guid))
        from app import endurance   # late, as in `start`
        if (squad := self.slot_teams.get(car_id)) and (letters := endurance.initials(name)):
            said = (gen, _latin(f"{squad[:40]} {letters}"))
            if self._name_sent.get(car_id) != said:
                self._name_sent[car_id] = said
                self.send(encode_send_chat(car_id, "\t\t\t\t$" + NAME_WORD + said[1]))

    def _state(self, car_id: int, rest: str) -> None:
        """Endurance: what a shared car has left (the driver's script, every few seconds). Kept for whoever sits in it next. Only the connection that was already
        handed the kept one is heard; numbers outside what a car can have are refused whole."""
        now = time.monotonic()
        if car_id not in self.board.shared or self._state_gen.get(car_id) != self._gen.get(car_id, 0) or now - self._state_last.get(car_id, float("-inf")) < 2.0:
            return
        parts = rest.split(":")
        try:
            groups = [[float(x) for x in p.split(",")] for p in parts]
        except ValueError:
            return
        limits = ((1, 0, 500), (4, 0, 1000), (1, -1000, 1000), (4, 0, 1_000_000))   # fuel l, body damage km/h, engine life, tyre virtual km
        if len(groups) != 4 or any(len(g) != n or not all(lo <= v <= hi for v in g) for g, (n, lo, hi) in zip(groups, limits, strict=True)):
            return
        self._state_last[car_id] = now
        self._state_by[car_id] = str((self.cars.get(car_id) or {}).get("driver_guid") or "")
        self._car_state[car_id] = ":".join(",".join(f"{v:g}" for v in g) for g in groups)

    def _too_late(self, car_id: int, now: float) -> bool:
        """Endurance `late_join_min`: a car that was not in the race by that minute stays out; one that was (a driver swap, a reconnection) always comes back. A race whose
        start this manager did not see (a restart) lets everybody in."""
        limit = (getattr(self, "endurance_rules", None) or {}).get("late_join_min", 0)
        if not limit or self._raced is None or (self.session or {}).get("session_type") != 3 or not self.session_t0:
            return False
        if now - self.session_t0 <= limit * 60:
            self._raced.add(car_id)
        return car_id not in self._raced

    def _kick_qualy_banned(self, cars: list[dict]) -> None:
        """The league keeps some drivers from qualifying (app/league.py): they are kicked while the server is in qualifying and can come
        back for the race, without a qualifying time (so they start last)."""
        from app import league   # (late: league imports servers, which imports this module)
        for car in cars:
            if car.get("driver_guid") and league.qualy_banned(self.server_id, car["driver_guid"]):
                self.send(encode_kick_user(car["car_id"]))
                metrics.enqueue(self.server_id, "qualy_ban_kick", guid=car["driver_guid"], name=car.get("driver_name"))

    def _record(self, e: dict) -> None:
        """Feed the metrics log with the events worth counting."""
        t, sid = e["type"], self.server_id
        track = self.board.session.get("track")
        if t == "new_connection":
            metrics.enqueue(sid, "join", guid=e["driver_guid"], name=e["driver_name"], car=e["car_model"], track=track)
        elif t == "connection_closed":
            metrics.enqueue(sid, "leave", guid=e.get("driver_guid"), name=e.get("driver_name"), car=e.get("car_model"), track=track)   # (.get: a slot found empty by `sweep` closes a car whose card may have no guid)
        elif t == "lap_completed":
            d = self.board._by_car(e["car_id"])
            metrics.enqueue(sid, "lap", guid=d.guid if d else None, name=d.name if d else None, car=d.model if d else None,
                        track=track, value=e["laptime_ms"], cuts=e["cuts"])
        elif t == "new_session":
            metrics.enqueue(sid, "session", name=e["name"], track=track, value=e["session_type"])

    def add_telemetry(self, car_id: int, sample: dict) -> bool:
        """Store an in-game-app sample and stream it. False if it came too soon (rate limit)."""
        now = time.time()
        prev = self.telemetry.get(car_id)
        if prev and now - prev["ts"] < TELEMETRY_MIN_INTERVAL:
            return False
        sample = {**sample, "ts": now}
        self.telemetry[car_id] = sample
        self._push({"type": "telemetry", "car_id": car_id, **sample})
        return True

    def snapshot(self) -> dict[int, dict]:
        """Cars, fresh app telemetry and ACSP signal age; 'stale' is not proof of disconnection."""
        now, mono = time.time(), time.monotonic()
        stamps = dict(self.field.stamp)
        return {
            i: {**c, **({"telemetry": t} if (t := self.telemetry.get(i)) and now - t["ts"] < TELEMETRY_TTL else {}),
                "signal": "stale" if stamps.get(i) and mono - stamps[i] > 3 else "fresh" if i in stamps else "unknown",
                "signal_age_s": round(max(0, mono - stamps[i]), 1) if i in stamps else None}
            for i, c in list(self.cars.items())
        }

    def send(self, data: bytes) -> None:
        if self.transport:
            self.transport.sendto(data)

    async def hello(self) -> None:
        """The plugin socket is bound right after acServer is spawned, so its startup packets are lost and it does not
        know us yet. Ask for the session and for car positions until it answers (it only sends positions on request)."""
        for _ in range(30):
            self.send(encode_get_session_info(-1))
            self.send(encode_realtime_pos_interval(POS_INTERVAL_MS))
            await asyncio.sleep(1)
            if self.session:
                self.send(encode_realtime_pos_interval(POS_INTERVAL_MS))
                for car_id in range(self.car_slots):  # re-attached to a running server: it will not announce the cars already on it
                    self.send(encode_get_car_info(car_id))
                return

    async def sweep(self) -> None:
        """acServer does not always say that a car left (a kick for a wrong checksum sends NEW_CONNECTION and no CONNECTION_CLOSED): ask it, every SWEEP_S, about the slots we
        think are taken; the answer for an empty one closes the car in `_apply`."""
        while True:
            await asyncio.sleep(SWEEP_S)
            try:
                from app import anticheat_log, setupcheck
                if time.monotonic() - self._anticheat_snap >= 60:
                    self._anticheat_snap = time.monotonic()
                    cars = {i: dict(c) for i, c in list(self.cars.items())}
                    shadows = self.shadow.verdicts()
                    await asyncio.to_thread(lambda: self.gearing.verdicts(setupcheck.gear_groups(self.server_id, cars)))   # (logs the gearing of each car: it was only measured when /admin/setup asked)
                    for i, car in cars.items():
                        guid = car.get("driver_guid")
                        if not guid:
                            continue
                        sh = shadows.get(i) or {}
                        if sh.get("guid") != guid:
                            sh = {}
                        script = setupcheck.script_status(self.server_id, i, guid, sh.get("moving_s_ago"))
                        anticheat_log.log(self.server_id, "snap", guid, {"car": car.get("car_model"), "clock": sh.get("clock"), "signal": sh.get("signal"), "script": script})
                await asyncio.to_thread(anticheat_log.flush)
            except Exception:
                log.exception("anti-cheat calibration sweep")
            try:
                from app import endurance
                now = time.time()
                for car_id, text in endurance.remind(self.board, self.endurance_rules, now, self._stint_sent) + endurance.swaps_due(self.board, self.endurance_rules, now, self._stint_sent):
                    self._pit_notice(car_id, text)
                for car_id, start in endurance.unverified(self.board, time.time(), self._who_missing, self.endurance_rules):
                    self.send(encode_send_chat(car_id, "Falta el hub CSP: no sabemos quién conduce este coche / The CSP hub is missing: we cannot tell who drives this car"))
            except Exception:
                log.exception("endurance reminders")
            for car_id, car in list(self.cars.items()):
                self._asked[car_id] = car.get("driver_guid")
                self.send(encode_get_car_info(car_id))

    def close(self) -> None:
        if self._hello:
            self._hello.cancel()
        if self._sweep:
            self._sweep.cancel()
        if self.grid_task:
            self.grid_task.cancel()
        if self.transport:
            self.transport.close()


async def connect(
    server_id: int, remote_port: int, local_port: int, host: str = "127.0.0.1", car_slots: int = 0
) -> ACSPClient:
    """Bind our side of the plugin socket and target acServer's local port. `car_slots` > 0 when the server is already
    running: its car slots are asked for who sits in them."""
    loop = asyncio.get_running_loop()
    protocol = ACSPClient(server_id)
    protocol.car_slots = car_slots
    from app import endurance, practicekeep   # late: practicekeep imports the board, and the board is imported here
    protocol.board.slot_guids, protocol.endurance_rules, protocol.slot_teams = endurance.load(server_id)
    protocol.board.shared = frozenset(protocol.board.slot_guids)   # the cars of a driver swap (a GUID «a;b»): one car for all its drivers; and the time-at-the-wheel rules
    if kept := practicekeep.load(server_id):
        practicekeep.seed(protocol.board, kept.drivers)
    transport, _ = await loop.create_datagram_endpoint(
        lambda: protocol,
        local_addr=(host, local_port),
        remote_addr=(host, remote_port),
    )
    _big_rcvbuf(transport.get_extra_info("socket"))
    protocol._hello = asyncio.create_task(protocol.hello())
    protocol._sweep = asyncio.create_task(protocol.sweep())
    return protocol
