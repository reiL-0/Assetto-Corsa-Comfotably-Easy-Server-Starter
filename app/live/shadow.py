"""Anti-cheat SHADOW MODE (phase 2): what the server sees of each car, shown at /admin/setup and never acted on. Nothing here kicks, warns or penalises: the thresholds are first guesses to
be tuned against real races before anything (phase 3) may act on them.

- clock: the lap time the client reports in LAP_COMPLETED against the server's own monotonic clock between two consecutive crossings of that car. A game running faster or slower than real
  time (a speed hack, or a badly broken client) drifts by the same fraction every lap; network jitter is a few hundred ms per lap and averages out in the median. A lap is used only when it is
  the next one of the same driver (laps +1), between MIN_LAP_S and MAX_LAP_S, with no hole of more than HOLE_S in its CAR_UPDATEs (a stall or a lost link breaks the comparison).
- signal: position jumps between two CAR_UPDATEs much farther than the car could go (a lag switch, or packets lost and caught up) and freezes (the same position again and again while the car
  was moving: the client stopped sending). Signal QUALITY: a bad connection does the same. A jump that ends stopped is a teleport to the pits and is not counted.
- moving: when the server last saw the car above MOVING_MS (for app/setupcheck.py: a car rolling with no report from our script is missing data, never guilt).
- black box: the last RING_S seconds of each car's CAR_UPDATEs; `capture()` freezes a copy the first time an alert of a kind shows for that driver (MAX_CAPTURES each), with WHERE it was seen
  (`source`: "wire" = here, as it happened; "report" = a setup report; "query" = noticed when /admin/setup asked, so the trace ends then, not at the start of the anomaly).

Owners: one Shadow per ACSP client (app/live/acsp.py). observe_*() run on its event loop; verdicts(), capture() and captures() run in request threads: all under one lock that guards only
small copies. In memory only: a restart of the manager forgets it (this is evidence for a human watching, not a record).
ponytail: thresholds are guesses (no race measured); tune CLOCK_TOL, JUMP_* and FREEZE_S from the first sessions.
"""
import math
import statistics
import threading
import time
from collections import deque

from app import anticheat_log

RING_S = 30.0            # s of CAR_UPDATE kept per car (about 150 at 5 a second)
RING_MAX = 400           # samples, whatever the rate
MAX_CAPTURES = 8         # frozen traces per driver (one per kind: there are 7)
MOVING_MS = 5.0          # m/s: the car is rolling
HOLE_S = 3.0             # a gap of CAR_UPDATEs this long breaks a lap's clock comparison
MIN_LAP_S, MAX_LAP_S = 20.0, 1800.0
CLOCK_LAPS, CLOCK_MIN, CLOCK_TOL = 8, 3, 0.015   # last laps kept, laps needed, |client/server - 1| above this = odd
JUMP_DT = 1.0            # s: only two updates this close can show a jump (a longer gap is a hole, not a jump)
JUMP_FACTOR, JUMP_SLACK = 1.5, 25.0   # a move longer than the fastest speed of the two x dt x FACTOR + SLACK metres
JUMP_STOPPED = 1.0       # m/s: a jump that ends below this is a teleport to the pits
FREEZE_FROM = 10.0       # m/s: a car this fast that sends the same position again ...
FREEZE_S = 2.0           # ... for this long has frozen
SIGNAL_WINDOW = 300.0    # s the jumps and freezes are counted over
SIGNAL_ODD = 3           # events in the window = odd


class _Car:
    __slots__ = ("guid", "ring", "laps", "lap_at", "max_gap", "ratios", "events", "frozen_at", "freeze_counted", "moving_at", "captures", "clock_odd", "signal_odd", "fuel", "fuel_lap", "fuel_base", "fuel_alerts", "damage", "damage_impact")

    def __init__(self, guid: str) -> None:
        self.guid = guid
        self.fuel = self.fuel_lap = self.fuel_base = None
        self.fuel_alerts = set()
        self.damage = self.damage_impact = None
        self.ring: deque = deque(maxlen=RING_MAX)   # (wall time, mono, spline, speed, gear, rpm, x, z)
        self.laps: int | None = None                # laps at the last crossing
        self.lap_at: float | None = None            # monotonic time of the last crossing
        self.max_gap = 0.0                          # longest CAR_UPDATE gap since that crossing
        self.ratios: deque = deque(maxlen=CLOCK_LAPS)
        self.events: deque = deque(maxlen=200)      # (mono, "jump" | "freeze")
        self.frozen_at: float | None = None         # mono since the position stopped changing at speed
        self.freeze_counted = False                 # this freeze already counted (one event per freeze, however long)
        self.moving_at: float | None = None
        self.captures: list[dict] = []
        self.clock_odd = self.signal_odd = False


def _speed(velocity) -> float:
    try:
        s = math.hypot(float(velocity[0]), float(velocity[2]))
    except (TypeError, ValueError, IndexError):
        return float("nan")
    return s


class Shadow:
    def __init__(self, server_id=None) -> None:
        self.server_id = server_id
        self._lock = threading.Lock()
        self._cars: dict[int, _Car] = {}

    def _car(self, car_id: int, guid: str) -> _Car:
        c = self._cars.get(car_id)
        if c is None or c.guid != guid:   # (a new driver in the slot: nothing of the old one is theirs)
            c = self._cars[car_id] = _Car(guid)
        return c

    def drop(self, car_id: int) -> None:
        with self._lock:
            self._cars.pop(car_id, None)

    def new_session(self) -> None:
        """A new session: the lap clock starts again (the first crossing of a session is not the next lap of the last one). The ratios measured so far, the traces and the captures stay
        with their drivers: the game's clock is the driver's, not the session's."""
        with self._lock:
            for c in self._cars.values():
                c.laps = c.lap_at = None
                c.max_gap = 0.0

    def observe_update(self, car_id: int, guid: str | None, pos, velocity, gear, rpm, spline, mono: float | None = None, wall: float | None = None) -> None:
        if not guid or not 0 <= car_id <= 255:
            return
        speed = _speed(velocity)
        try:
            x, z = float(pos[0]), float(pos[2])
        except (TypeError, ValueError, IndexError):
            return
        if not (math.isfinite(speed) and math.isfinite(x) and math.isfinite(z)):
            return
        mono = time.monotonic() if mono is None else mono
        wall = time.time() if wall is None else wall
        with self._lock:
            c = self._car(car_id, guid)
            prev = c.ring[-1] if c.ring else None
            c.ring.append((wall, mono, float(spline) if isinstance(spline, (int, float)) and math.isfinite(spline) else None, speed, gear, rpm, x, z))
            while c.ring and mono - c.ring[0][1] > RING_S:
                c.ring.popleft()
            if speed > MOVING_MS:
                c.moving_at = mono
            if prev is None:
                return
            dt = mono - prev[1]
            if c.lap_at is not None:
                c.max_gap = max(c.max_gap, dt)
            moved = math.hypot(x - prev[6], z - prev[7])
            if 0 < dt <= JUMP_DT and speed >= JUMP_STOPPED and moved > max(speed, prev[3]) * dt * JUMP_FACTOR + JUMP_SLACK:
                self._event(c, car_id, mono, "jump")
            if moved == 0.0 and prev[3] >= FREEZE_FROM and dt <= JUMP_DT:   # (updates that keep coming with the same place: a hole with no updates is no freeze)
                c.frozen_at = c.frozen_at if c.frozen_at is not None else prev[1]
                if mono - c.frozen_at >= FREEZE_S and not c.freeze_counted:
                    self._event(c, car_id, mono, "freeze")
                    c.freeze_counted = True
            else:   # (it moved, or it was standing still before: not a freeze)
                c.frozen_at, c.freeze_counted = None, False

    def _event(self, c: _Car, car_id: int, mono: float, kind: str) -> None:
        c.events.append((mono, kind))
        n = sum(1 for t, _k in c.events if mono - t <= SIGNAL_WINDOW)
        if n >= SIGNAL_ODD and not c.signal_odd:
            c.signal_odd = True
            self._capture(c, "signal", "wire")

    def observe_lap(self, car_id: int, guid: str | None, laptime_ms, laps, mono: float | None = None) -> None:
        if not guid or not 0 <= car_id <= 255:
            return
        mono = time.monotonic() if mono is None else mono
        with self._lock:
            c = self._car(car_id, guid)
            try:
                lap_s, laps = int(laptime_ms) / 1000.0, int(laps)
            except (TypeError, ValueError):
                c.laps = c.lap_at = None
                return
            last = c.ring[-1][1] if c.ring else None
            tail = mono - max(last, c.lap_at) if last is not None and c.lap_at is not None else float("inf")   # (the silence before this crossing counts too: a lap with no update at all is not compared)
            if c.lap_at is not None and c.laps is not None and laps == c.laps + 1 and MIN_LAP_S <= lap_s <= MAX_LAP_S and max(c.max_gap, tail) <= HOLE_S:
                wall = mono - c.lap_at
                if wall > 0:
                    c.ratios.append(lap_s / wall)
                    anticheat_log.log(self.server_id, "lap", guid, {"lap_s": lap_s, "wall_s": wall, "ratio": lap_s / wall})
                    if len(c.ratios) >= CLOCK_MIN and abs(statistics.median(c.ratios) - 1) > CLOCK_TOL and not c.clock_odd:
                        c.clock_odd = True
                        self._capture(c, "clock", "wire")
            c.laps, c.lap_at, c.max_gap = laps, mono, 0.0

    def _capture(self, c: _Car, kind: str, source: str) -> None:
        if len(c.captures) >= MAX_CAPTURES or any(x["kind"] == kind for x in c.captures):
            return
        anticheat_log.log(self.server_id, "alert", c.guid, {"kind": kind}, real_guid=c.guid)
        c.captures.append({"kind": kind, "source": source, "at": time.time(),
                           "samples": [[round(w, 2), None if s is None else round(s, 4), round(v, 2), g, r, round(x, 1), round(z, 1)] for w, _m, s, v, g, r, x, z in c.ring]})

    def capture(self, car_id: int, guid: str, kind: str, source: str) -> None:
        """Freeze the car's trace for an alert seen outside the wire (a setup report, or /admin/setup's query): once per kind and driver."""
        with self._lock:
            c = self._cars.get(car_id)
            if c is not None and c.guid == guid:
                self._capture(c, kind, source)

    def observe_impact(self, car_id, guid):
        with self._lock:
            c = self._cars.get(car_id)
            if c and c.guid == guid and c.ring and c.ring[-1][3] >= 15 and c.damage is not None:
                c.damage_impact = list(c.damage)

    def observe_fuel(self, car_id, guid, fuel, in_pits, damage=None):
        """Return informative observations from self-reported fuel and server laps."""
        with self._lock:
            c = self._car(car_id, guid)
            speed = c.ring[-1][3] if c.ring else None
            moving = speed is not None and speed > MOVING_MS
            kinds = []
            if damage is not None:
                if c.damage_impact is not None and damage == c.damage_impact:
                    kinds.append("damage_frozen")
                c.damage_impact = None
                c.damage = list(damage)
            if fuel is None:
                for kind in kinds:
                    anticheat_log.log(self.server_id, "alert", guid, {"kind": kind, "level": "info"}, real_guid=guid)
                return [{"key": kind, "level": "info"} for kind in kinds]
            if c.fuel is not None and fuel > c.fuel + 0.05 and (moving or in_pits is False):
                kinds.append("refuel_moving")
            if not moving or c.laps is None:
                c.fuel_base = c.fuel_lap = None
            elif c.fuel_base is None or abs(fuel - c.fuel_base) > 0.05 or c.laps < c.fuel_lap:
                c.fuel_base, c.fuel_lap = fuel, c.laps
                c.fuel_alerts.discard("fuel_frozen")
            elif c.laps - c.fuel_lap >= 3 and "fuel_frozen" not in c.fuel_alerts:
                kinds.append("fuel_frozen")
            c.fuel = fuel
            c.fuel_alerts.update(kinds)
            for kind in kinds:
                anticheat_log.log(self.server_id, "alert", guid, {"kind": kind, "level": "info"}, real_guid=guid)
            return [{"key": kind, "level": "info"} for kind in kinds]

    def captures(self, car_id: int, guid: str) -> list[dict]:
        """The driver's frozen traces, samples included: [wall time, spline, speed m/s, raw gear, rpm, x, z]."""
        with self._lock:
            c = self._cars.get(car_id)
            return [dict(x) for x in c.captures] if c is not None and c.guid == guid else []

    def verdicts(self, now: float | None = None) -> dict[int, dict]:
        """slot -> {guid, moving_s_ago, clock{status learning|ok|odd, dev_pct, laps}, signal{status ok|odd, jumps, freezes}, captures[{kind, source, at, n}]}."""
        now = time.monotonic() if now is None else now
        out = {}
        with self._lock:
            for slot, c in self._cars.items():
                ratios = list(c.ratios)
                ev = [k for t, k in c.events if now - t <= SIGNAL_WINDOW]
                if len(ratios) < CLOCK_MIN:
                    clock = {"status": "learning", "dev_pct": None, "laps": len(ratios)}
                else:
                    dev = statistics.median(ratios) - 1
                    clock = {"status": "odd" if abs(dev) > CLOCK_TOL else "ok", "dev_pct": round(dev * 100, 2), "laps": len(ratios)}
                jumps, freezes = ev.count("jump"), ev.count("freeze")
                out[slot] = {"guid": c.guid, "moving_s_ago": None if c.moving_at is None else round(now - c.moving_at, 1), "clock": clock,
                             "signal": {"status": "odd" if jumps + freezes >= SIGNAL_ODD else "ok", "jumps": jumps, "freezes": freezes},
                             "captures": [{"kind": x["kind"], "source": x["source"], "at": x["at"], "n": len(x["samples"])} for x in c.captures]}
        return out
