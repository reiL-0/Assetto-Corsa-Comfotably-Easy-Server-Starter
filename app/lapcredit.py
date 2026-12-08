"""The lap a driver swap loses (docs/endurance-lap-credit.md): the game of the driver who gets in only sends a lap whose every sector IT crossed, so a car whose pit box is BEFORE the line
loses the lap on the way out. `Tracker` decides it from the positions alone (no I/O); the write puts it on acServer's own counter, so the game's standings and its flag are right too, and
`<result>.lapcredit` beside the result file makes the web and the sanctions count it (app/results.py)."""
import json
import logging
import math
import struct
import time

from app import gridtimes

log = logging.getLogger("acm.lapcredit")

LEADER_LAPS = 0x83F45E8          # main.LeaderLapCount (uint32), the build of gridtimes.ACSERVER_SHA256
LEADER_FINISHED = 0x83F4591      # main.LeaderHasCompletedLastLap (bool)
LAP_COUNTER, TOTAL_TIME = 24, 36   # offsets of the slices in main.SessionResult (BestLaps, bestLapRank, LapCounter, TotalTime, ...)
STILL_KMH = 5.0
SAME_BOX_M = 8.0
MATCH_S = 30.0    # the driver who gets in is seen standing where the car was left this soon after joining
WAIT_S = 5.0      # after his first crossing, for the lap his game may still send
JUMP = 0.1        # more than this of a lap between two positions is a teleport, not driving


class Car:
    def __init__(self) -> None:
        self.spline = self.pos = None
        self.kmh = 0.0
        self.driven = 0.0      # of a lap, without jumps, since the last crossing
        self.lap_at = None     # wall time of the last lap
        self.pending = None    # {"pos", "count", "total"}: the lap the car may lose
        self.joined = self.crossed = None
        self.matched = False


class Tracker:
    """One per race. `read(car)` -> (laps, total ms) acServer has for the car, or None."""

    def __init__(self, read) -> None:
        self.read = read
        self.cars: dict[int, Car] = {}

    def car(self, car_id: int) -> Car:
        return self.cars.setdefault(car_id, Car())

    def left(self, car_id: int) -> None:
        c = self.car(car_id)
        if c.pending and c.crossed is None:
            c.joined, c.matched = None, False   # (got out again before the line: the same lap is still owed)
        elif c.crossed is None and c.spline is not None and c.kmh < STILL_KMH and c.spline > 0.5 and c.driven >= c.spline - JUMP:
            if (now := self.read(car_id)) is not None:
                c.pending = {"pos": c.pos, "count": now[0], "total": now[1]}
        c.spline = None

    def joined(self, car_id: int, now: float) -> None:
        c = self.car(car_id)
        c.spline, c.driven, c.joined, c.matched = None, 0.0, now, False

    def lap(self, car_id: int, now: float) -> None:
        c = self.car(car_id)
        c.lap_at, c.pending, c.crossed = now, None, None

    def update(self, car_id: int, spline: float, pos, kmh: float, now: float) -> None:
        c = self.car(car_id)
        last, c.spline, c.pos, c.kmh = c.spline, spline, tuple(pos), kmh
        p = c.pending
        if p and c.joined is not None and not c.matched and kmh < STILL_KMH and now - c.joined <= MATCH_S:
            c.matched = math.dist(pos[:3], p["pos"][:3]) <= SAME_BOX_M
        if last is None:
            return
        step = spline - last
        crossed = step < -0.5
        step += 1 if step < -0.5 else -1 if step > 0.5 else 0
        if abs(step) > JUMP:
            c.driven = 0.0
            return
        c.driven += step
        if crossed:
            c.driven = 0.0
            if p and c.crossed is None:
                if c.matched:
                    c.crossed = now
                else:
                    c.pending = None

    def due(self, now: float) -> list[tuple[int, dict, float]]:
        """[(car, pending, crossing time)] of the laps nobody sent; each is given out once."""
        out = []
        for car_id, c in self.cars.items():
            if c.crossed is not None and now - c.crossed >= WAIT_S:
                if c.pending:
                    out.append((car_id, c.pending, c.crossed))
                c.pending, c.crossed = None, None
        return out


def _slot(mem, offset: int, sid: int) -> int:
    base, n, _ = struct.unpack("<III", mem.read(gridtimes.CURRENT_RESULT + offset, 12))
    if not (sid < n <= gridtimes.MAX_SLOTS):
        raise gridtimes.GridError(f"slot {sid} does not fit in {n}")
    return base + 4 * sid


def _u32(mem, addr: int) -> int:
    return struct.unpack("<I", mem.read(addr, 4))[0]


def counters(mem, sid: int) -> tuple[int, int]:
    cars_base, cn, _ = struct.unpack("<III", mem.read(gridtimes.CARS, 12))
    car = _u32(mem, cars_base + 4 * sid) if sid < cn <= gridtimes.MAX_SLOTS else 0
    if not car or mem.read(car + gridtimes.CAR_SESSION_ID, 1)[0] != sid:
        raise gridtimes.GridError(f"main.Cars[{sid}] is not slot {sid}")
    return _u32(mem, _slot(mem, LAP_COUNTER, sid)), _u32(mem, _slot(mem, TOTAL_TIME, sid))


def write(mem, sid: int, session_index: int, expected: int, add_ms: int, race_laps: int) -> int:
    """One more lap for `sid`, only if acServer still has `expected` laps for it (else it counted it itself), the flag is not out and it is not the race's last lap. Returns the new total ms.
    ponytail: read and write are microseconds apart, not atomic; acServer only touches this slot's counter when this car sends a lap, and it is a whole lap from the next one."""
    if struct.unpack("<i", mem.read(gridtimes.CURRENT_INDEX, 4))[0] != session_index:
        raise gridtimes.GridError("the session changed")
    laps, total = counters(mem, sid)
    if laps != expected:
        raise gridtimes.GridError(f"acServer has {laps} laps, not {expected}: it counted it itself")
    if mem.read(LEADER_FINISHED, 1)[0]:
        raise gridtimes.GridError("the chequered flag is out: for the stewards")
    if race_laps and laps + 1 >= race_laps:
        raise gridtimes.GridError("it is the last lap of the race: for the stewards")
    total += add_ms
    mem.write(_slot(mem, TOTAL_TIME, sid), struct.pack("<I", total))
    mem.write(_slot(mem, LAP_COUNTER, sid), struct.pack("<I", laps + 1))
    if laps + 1 > _u32(mem, LEADER_LAPS):
        mem.write(LEADER_LAPS, struct.pack("<I", laps + 1))
    return total


def _on_memory(client, do):
    """`do(mem)` on the acServer of this client's server, or None (not running, another build, memory not as expected)."""
    from app import supervisor
    inst = supervisor.get(client.server_id)
    if not inst or not inst.pid:
        return None
    try:
        if not gridtimes.known_binary(inst.pid, inst.started_at):
            return None
        mem = gridtimes.Mem(inst.pid)
        try:
            return do(mem)
        finally:
            mem.close()
    except (gridtimes.GridError, OSError) as e:
        log.warning("server %s: lap not credited: %s", client.server_id, e)
        return None


def on_event(client, event: dict) -> None:
    """Fed by the ACSP client with every event: a race with shared cars only."""
    t = event["type"]
    if t == "new_session":
        client.lap_tracker, client.lap_credits = None, []
        return
    session = client.session or {}
    car_id = event.get("car_id")
    if session.get("session_type") != 3:
        return
    if t == "car_update" and client.lap_tracker:   # (any car moving ticks the wait: the one that is owed may be gone again)
        for sid, pending, at in client.lap_tracker.due(time.time()):
            _credit(client, sid, pending, at)
    if car_id not in client.board.shared:
        return
    if client.lap_tracker is None:
        client.lap_tracker = Tracker(lambda sid: _on_memory(client, lambda m: counters(m, sid)))
    tracker, now = client.lap_tracker, time.time()
    if t == "connection_closed":
        tracker.left(car_id)
    elif t == "new_connection" and not event.get("answer"):
        tracker.joined(car_id, now)
    elif t == "lap_completed":
        tracker.lap(car_id, now)
    elif t == "car_update":
        v = event.get("velocity") or (0, 0, 0)
        tracker.update(car_id, event["spline_pos"], event["pos"], math.hypot(v[0], v[2]) * 3.6, now)


def _credit(client, sid: int, pending: dict, at: float) -> None:
    session, since = client.session or {}, client.lap_tracker.car(sid).lap_at
    ms = max(1, int((at - since) * 1000) if since else int((at - client.session_t0) * 1000) - pending["total"])
    total = _on_memory(client, lambda m: write(m, sid, session.get("session_index"), pending["count"], ms, session.get("laps") or 0))
    if total is None:
        return
    client.lap_tracker.car(sid).lap_at = at
    d = client.board._by_car(sid)
    if d:
        d.laps, d.total_ms = d.laps + 1, d.total_ms + ms
        if d.stints and d.stints[-1]["end"] is None:
            d.stints[-1].setdefault("laps", []).append(at)
    client.field.completed_laps[sid] = pending["count"] + 1
    client.lap_credits.append({"car_id": sid, "guid": d.guid if d else "", "name": d.name if d else "", "ms": ms, "at": total})
    log.info("server %s: car %s gets the lap its driver swap lost (%s laps now)", client.server_id, sid, pending["count"] + 1)


def file(server_id: int, filename: str, credits: list[dict], results_dir) -> None:
    """The session ended and acServer wrote `filename`: its credited laps go beside it. ponytail: memory only until here; a manager restart mid-race leaves the web one lap short."""
    name = str(filename).replace("\\", "/").rsplit("/", 1)[-1]
    if not credits or not name.endswith("_RACE.json"):
        return
    try:
        (results_dir / (name[: -len(".json")] + ".lapcredit")).write_text(json.dumps(credits))
    except OSError:
        log.exception("could not write the credited laps of %s", name)
