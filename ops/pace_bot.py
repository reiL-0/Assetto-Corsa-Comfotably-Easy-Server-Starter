"""A pace car without the game: a fake driver (ops/fake_client.py) that drives the track's own AI line and does what the hub of a real pace car does
(static/csp/opr_hub.lua: modPaceCar / applyPaceCar), so any server can have its pace car by script, with no AC client and no GPU.

  * It asks the website what the race director wants:  GET {base}/api/csp/state?server=ID  ->  {"pacecar": {"car": slot, "kmh": N, "mode": "wait|lead|in"}}
    (it is the pace car only when `car` is its own slot; any other answer = it waits in the pits).
  * wait: parked in the pit lane. lead: leaves the pits, laps the fast line at `kmh` (speeds up 5 km/h per second, slows down 8, like the hub). in: keeps the pace
    to the pit entry, then 80 km/h along the pit lane and parks at its box (the middle of the pit lane). tp: panic, it jumps to its box and parks.
  * It says it is in the pit lane the way the hub does:  GET {base}/api/csp/pit?server=ID&slot=S&name=N&pit=0|1  (when it changes, and a yes again every PIT_REFRESH s): that is what lets the manager give the green.
  * The track's two lines (fast_lane.ai + pit_lane.ai) come from the manager's copy kept when the track was uploaded (`--lines`, <data_dir>/pace_lines/<track>/<layout or ->/: the server's content does not keep `ai/`),
    else from `--content`'s tracks/<track>[/<config>]/ai. Read at every connection, so a track change = a restart = a new handshake. A track uploaded before this existed has to be uploaded again (or its two files copied there).
  * It joins only while the session says `pace_source: "bot"` (state of the manager; "off" and "real" keep it out, and it leaves the server when the setting changes). It reconnects by itself (backoff) when the server restarts or drops it. Needs the server to know its GUID (the pace car's SteamID of the manager) in the entry list.

    python3 ops/pace_bot.py --host 127.0.0.1 --port 9600 --guid 7656119... --name "Pace Car" --server 2 --base https://staging.example --lines /opt/acm-staging/data/pace_lines

ponytail: the box is the middle of the pit lane (not the car's own box); entering/leaving the pit spline is a jump of a few metres; no collision avoidance, other clients see a car they
cannot push. `YAW`: the heading is atan2(dx, dz) of the line (and the speed vector goes the same way); fake_client sends -yaw as the rotation because the game turns the car by -rotation.x (acs.exe createFromEuler). Not yet seen on a real client.
"""
from __future__ import annotations

import argparse
import bisect
import importlib.util
import json
import math
import os
import re
import struct
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

PC_UP, PC_DOWN, PIT_KMH = 5.0, 8.0, 80.0   # the hub's: km/h per second it may speed up / slow down, and the speed it comes into the pits at
PC_A_LAT = 9.0   # m/s2 (about 0.9 g): the sideways acceleration a PACE CAR asks of any car that may follow it (a road car as much as a prototype): the corner speed it keeps whatever the manager's pace says
CORNER_SAMPLE_M = 2.0
BRAKE_MAX, STOP_KMH = 25.0, 1.0   # coming in it follows a braking curve (constant PC_DOWN); only when it is above the curve it may slow down this fast (km/h per second, never a step); the speed it creeps the last metres at
HZ = 18
LATERAL_MPS = 1.2   # m/s a car moves sideways to pass or to let by (a lane change over ~2 s)
MERGE_M = 3.0   # a pit lane point within this of the fast line is on the track's width (ops/race_bot.py ON_TRACK_M is the same number)
SEAM_M = 15.0   # m over which the gap between the pit lane line and the fast line (up to ~1 m on real tracks) is closed after the car moves from one to the other
LINE_M = 40.0   # a pit lane further than this from the start/finish line has no line of its own to count laps on
BOX_SLIDE = 25.0   # metres before and after the box over which the car moves from the lane line to the box
BOX_MAX_M = 40.0   # a box further than this from the pit lane line belongs to another layout
NO_BOX_WAIT = 600.0   # s before looking again when the track has no box for this slot (joining and leaving every few seconds would fill the chat)

_ks = importlib.util.spec_from_file_location("kinematics", Path(__file__).resolve().parent / "kinematics.py")
kinematics = importlib.util.module_from_spec(_ks)
sys.modules.setdefault("kinematics", kinematics)   # (dataclass(slots=True) looks its module up here)
_ks.loader.exec_module(kinematics)
_spec = importlib.util.spec_from_file_location("fake_client", Path(__file__).resolve().parent / "fake_client.py")
fc = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("fake_client", fc)
_spec.loader.exec_module(fc)


class Spline:
    """An AC .ai line: header (version 7, count, 0, 0) then `count` points of (x, y, z, distance from the start, id) as little-endian floats/int. The rest of the file (speeds, widths...) is not read."""

    def __init__(self, pts, closed: bool):
        self.pts, self.closed = pts, closed
        self.cum = [0.0]
        for a, b in zip(pts, pts[1:] + ([pts[0]] if closed else [])):
            self.cum.append(self.cum[-1] + math.dist(a, b))
        self.total = self.cum[-1]

    @classmethod
    def load(cls, path, closed: bool):
        d = Path(path).read_bytes()
        ver, n = struct.unpack_from("<2i", d) if len(d) >= 16 else (0, 0)
        if ver != 7 or n < 2 or len(d) < 16 + 20 * n:
            raise ValueError(f"{path}: not a version 7 .ai line")
        return cls([struct.unpack_from("<3f", d, 16 + 20 * i) for i in range(n)], closed)

    def at(self, s: float):
        """(x, y, z, yaw) at the distance `s` (wraps on a closed line, stops at the end of an open one)."""
        s = s % self.total if self.closed else min(max(s, 0.0), self.total)
        i = min(bisect.bisect_right(self.cum, s) - 1, len(self.pts) - 1)
        a = self.pts[i]
        b = self.pts[(i + 1) % len(self.pts)] if (self.closed or i + 1 < len(self.pts)) else a
        seg = self.cum[i + 1] - self.cum[i] if i + 1 < len(self.cum) else 0.0
        f = (s - self.cum[i]) / seg if seg > 0 else 0.0
        dx, dz = b[0] - a[0], b[2] - a[2]
        yaw = math.atan2(dx, dz) if (dx or dz) else 0.0   # YAW: see the module note
        return a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, a[2] + (b[2] - a[2]) * f, yaw

    def curvature(self, s: float, half: float = 3.0) -> float:
        """1/m, + = turning left (the heading falls: yaw = atan2(dx, dz) grows to the right), from the heading `half` m behind to `half` m ahead."""
        d = (self.at(s - half)[3] - self.at(s + half)[3] + math.pi) % (2 * math.pi) - math.pi
        return d / (2 * half)

    def nearest(self, p) -> float:
        """Distance along the line of the point nearest to `p` (a vertex is enough: the points are ~1.5 m apart)."""
        i = min(range(len(self.pts)), key=lambda k: math.dist(self.pts[k], p))
        return self.cum[i]


_CSP_TRACK = re.compile(r"csp/\d+/\.\./(?:[A-Za-z0-9_]+/\.\./)?([^/]+)")   # the same as app/csp.py `clean_track` (this script runs alone, it cannot import the app)


def find_ai(content: str, track: str, config: str = "", lines: str = "") -> Path:
    """Where the two lines of the track are: the manager's own copy `<lines>/<track>/<config or ->/` (kept when the track is uploaded: the server's content does not keep `ai/`), else
    `<content>/tracks/<track>[/<config>]/ai` (a content folder that does have them)."""
    m = _CSP_TRACK.fullmatch(track or "")   # with CSP required the server's TRACK is `csp/<build>/../<track>` and the handshake gives it back like that: the folder is the last part
    track = m.group(1) if m else track
    if track in ("", ".", "..") or "/" in track or "\\" in track or "\0" in track:   # (the name is a folder name and nothing else: never a way out of the lines / content folders)
        raise FileNotFoundError(f"not a track folder name: {track!r}")
    found = []
    if lines:
        found.append(Path(lines) / track / (config or "-"))
    if content:
        base = Path(content) / "tracks" / track
        found += ([base / config / "ai"] if config else []) + [base / "ai"]
    for d in found:
        if (d / "fast_lane.ai").exists() and (d / "pit_lane.ai").exists():
            return d
    raise FileNotFoundError(f"no fast_lane.ai + pit_lane.ai for {track}/{config or '-'} (looked in {', '.join(map(str, found)) or 'nowhere: give --lines or --content'})")


GRID_GAP_M = 12.0     # metres between two grid slots
GRID_JOIN_S = 30.0    # a race whose rolling start begins this soon after the session: the pace car leads it from its grid slot (the pole the manager gave it), not from its box


def corner_profile(line, a_lat: float = PC_A_LAT, a_brake: float = PC_DOWN / 3.6 * 0.9, sample_m: float = CORNER_SAMPLE_M) -> list:
    """km/h the line allows every `sample_m` m for a car that corners at `a_lat` m/s2 and may slow down at `a_brake` m/s2 (a little under what it can really do: it starts to brake before the corner and
    arrives at its speed): sqrt(a_lat / curvature), then braked back from every corner over two laps. A pace car that drove the manager's pace through a chicane was the bug this fixes."""
    n = max(2, int(line.total / sample_m))
    ds = line.total / n
    v = [math.sqrt(a_lat / max(abs(line.curvature(i * ds + ds / 2)), 1e-4)) for i in range(n)]
    for _ in range(2):
        for i in range(n * 2 - 1, -1, -1):
            j = i % n
            v[j] = min(v[j], math.sqrt(v[(j + 1) % n] ** 2 + 2 * a_brake * ds))
    return [x * 3.6 for x in v]


class PaceBot:
    """The movement only: `step(dt, mode, kmh)` moves the car along its line; the I/O (server, website) is around it."""

    def __init__(self, fast: Spline, pit: Spline, box_offset: float = 0.0):
        self.box_offset = box_offset   # metres from the pit lane line to the box, + = to the LEFT of the direction of travel (measured on a real client: Imola rj_imola_2024 = 5.1)
        self.fast, self.pit = fast, pit   # (without a pit lane it could never say it is in the pits, which the green waits for: no pit_lane.ai = not started)
        self.entry = fast.nearest(pit.pts[0])   # where the pit lane leaves the fast line, and where it comes back
        self.exit = fast.nearest(pit.pts[-1])
        self.box = pit.total / 2
        self.slide = BOX_SLIDE   # m before and after the box over which it moves to the box (a race bot turns in later: its neighbours' boxes are ~6 m away)
        i = min(range(len(pit.pts)), key=lambda k: math.dist(pit.pts[k], fast.pts[0]))   # where the start/finish line crosses the pit lane: a lap through the pits is closed there (the line runs across both)
        if math.dist(pit.pts[i], fast.pts[0]) < LINE_M:
            self.pit_line = pit.cum[i]
        elif self.entry > self.exit:   # the pit lane replaces the stretch of track that holds the line, but its own points are far from the first point of the fast line (the .ai starts wherever it likes): the line is where the same share of the bypassed stretch has gone by
            before = fast.total - self.entry
            self.pit_line = pit.total * before / (before + self.exit) if before + self.exit > 0 else None
        else:
            self.pit_line = None   # (the pit lane does not bypass the line: the fast line's own crossing counts)
        self.up, self.down = PC_UP, PC_DOWN   # km/h per second it may speed up / slow down (a race bot, ops/race_bot.py, drives harder than a pace car)
        self.reset()

    @property
    def merge_s(self) -> float:
        """Distance along the pit lane from which it runs on the width of the track up to its exit (the connector that joins the racing line): a car that has to wait for a gap stops BEFORE it, not on the track. The pit lane's own length when it never leaves the track's width."""
        m = getattr(self, "_merge", None)
        if m is None:
            m, n, i = self.pit.total, len(self.fast.pts), None
            for k in range(len(self.pit.pts) - 1, -1, -1):   # from the exit backwards while it stays within ON_TRACK_M of the fast line (the nearest point moves along, so the search window follows)
                x, _, z = self.pit.pts[k]
                idx = range(n) if i is None else ((i + d) % n for d in range(-40, 41))
                i = min(idx, key=lambda q: (self.fast.pts[q][0] - x) ** 2 + (self.fast.pts[q][2] - z) ** 2)
                if math.hypot(self.fast.pts[i][0] - x, self.fast.pts[i][2] - z) > MERGE_M:
                    break
                m = self.pit.cum[k]
            self._merge = m
        return m

    def use_box(self, x: float, z: float):
        """Its real box (AC_PIT_N of the track): where along the pit lane it is, and how far to the side (+ = left of the direction of travel, as `box_offset`). Raises ValueError for a point that is
        not beside this pit lane (another layout's data)."""
        line, best = self.pit, None
        for i in range(len(line.pts) - 1):   # the nearest point of the line itself, not of its vertices
            (ax, _, az), (bx, _, bz) = line.pts[i], line.pts[i + 1]
            dx, dz = bx - ax, bz - az
            f = max(0.0, min(1.0, ((x - ax) * dx + (z - az) * dz) / (dx * dx + dz * dz or 1.0)))
            d = math.hypot(x - ax - f * dx, z - az - f * dz)
            if best is None or d < best[0]:
                best = (d, line.cum[i] + f * (line.cum[i + 1] - line.cum[i]))
        d, s = best
        if d > BOX_MAX_M:
            raise ValueError(f"the pit box is {d:.0f} m from the pit lane line: not this layout's")
        if not 0.5 < s < line.total - 0.5:
            raise ValueError("the pit box is beyond an end of the pit lane line")
        lx, _, lz, yaw = line.at(s)
        self.box, self.box_offset = s, -(x - lx) * math.cos(yaw) + (z - lz) * math.sin(yaw)
        self.reset()

    def reset(self):
        """A new session: back in the box, still (what the game does to every car)."""
        self.path, self.s, self.top, self.parked = "pit", self.box, 0.0, True
        self.lap_s = 0.0   # seconds since the last line crossing
        self.laps = 0
        self.seam, self.seam_left, self._last, self._was = (0.0, 0.0), 0.0, None, "pit"   # the gap left by a change of line, and what is left to close of it
        self.lateral, self.lateral_goal = 0.0, 0.0   # m off the fast line, + = left of the direction of travel (ops/race_bot.py moves over to pass); eased at LATERAL_MPS

    def grid(self, slot: int, gap: float = GRID_GAP_M):
        """Its slot on the race grid (the game puts every car there at a race start: 0 = pole, `gap` metres apart, the first one just behind the line), still."""
        self.path, self.s, self.top, self.parked = "fast", self.fast.total - gap * (slot + 1) - 6.0, 0.0, True
        self.lap_s, self.laps = 0.0, 0

    @property
    def in_pit(self) -> bool:
        return self.path == "pit"

    def step(self, dt: float, mode: str, kmh: float):
        """Moves by `dt` seconds. Returns the lap time in ms when the line was crossed this step, else None."""
        before = self.top
        was = self.path
        lap = self._step(dt, mode, kmh)
        self.seam_left = max(0.0, self.seam_left - max(before, self.top) / 3.6 * dt)
        if mode != "tp" and self.path != was and self._last is not None:   # a car moves between the two lines (pit lane <-> track): it does not jump the gap, it closes it over SEAM_M
            x, z = self._raw()[0], self._raw()[2]
            lx, lz, vx, vz = self._last
            self.seam, self.seam_left = (lx + vx * dt - x, lz + vz * dt - z), SEAM_M
        raw = self._raw()
        self._last = (raw[0] + self._seam_at()[0], raw[2] + self._seam_at()[1], raw[4][0], raw[4][2])
        return lap

    def corner_cap(self) -> float:
        """The speed this car may carry here on the track (km/h): what the corner ahead allows, braking included. Only the pace car asks for it; a race bot has its own, from its own grip."""
        cap = getattr(self, "_cap", None)
        if cap is None or cap[0] is not self.fast:
            cap = self._cap = (self.fast, corner_profile(self.fast))
        v, n = cap[1], len(cap[1])
        i = int(self.s / self.fast.total * n)
        return min(v[i % n], v[(i + 1) % n])

    def _seam_at(self):
        k = self.seam_left / SEAM_M
        return self.seam[0] * k, self.seam[1] * k

    def _step(self, dt: float, mode: str, kmh: float):
        lead = mode == "lead"
        if mode == "tp":   # panic: in its box at once, parked (what the game's «back to pits» does)
            if not (self.path == "pit" and self.parked):
                self.path, self.s = "pit", self.box
            self.top, self.parked, self.lateral, self.lateral_goal = 0.0, True, 0.0, 0.0
            return None
        if self.parked and not lead:
            self.top = 0.0
            self.lap_s += dt   # (the clock of the lap runs while it stands in its box: a pit stop is part of the lap)
            return None
        self.parked = False
        if self.path == "pit":
            goal = min(kmh, PIT_KMH) if lead or kmh > 0 else PIT_KMH   # (the pit lane limit is respected both ways; coming in with a speed asked for (a race bot behind another car) it may be slower)
            if not lead and self.s < self.box:   # coming in: it brakes for its box instead of stopping dead from the pit speed
                goal = min(goal, max(STOP_KMH, math.sqrt(2 * PC_DOWN / 3.6 * (self.box - self.s)) * 3.6))
        else:
            goal = kmh if (lead or kmh > 0) else PIT_KMH   # (on the track and not leading: it keeps the pace it had, or goes in at the pit speed, as the hub does)
            if not lead:   # it turns into the pit lane: it brakes along a curve that reaches the pit speed AT the entry (a clamp there was a dead stop for the cars behind)
                d = (self.entry - self.s) % self.fast.total
                goal = min(goal, math.sqrt((PIT_KMH / 3.6) ** 2 + 2 * PC_DOWN / 3.6 * d) * 3.6,
                           max(STOP_KMH, math.sqrt(2 * PC_DOWN / 3.6 * (d + self.box)) * 3.6))   # (and one that also stops it at its box: a short pit lane cannot do it from the pit speed)
        self.lateral += max(-LATERAL_MPS * dt, min(LATERAL_MPS * dt, self.lateral_goal - self.lateral))
        self.top = min(goal, self.top + self.up * dt) if self.top < goal else max(goal, self.top - (self.down if lead else max(BRAKE_MAX, self.down)) * dt)
        move, prev = self.top / 3.6 * dt, self.s
        self.lap_s += dt
        self.s += move
        lap = None
        if self.path == "pit":
            if self.pit_line is not None and prev < self.pit_line <= self.s:   # the line of the pit lane: it closes the lap like the one on the track (the first one is the out lap)
                if self.laps:
                    lap = int(self.lap_s * 1000)
                self.laps += 1
                self.lap_s = 0.0
            if lead and self.s >= self.pit.total:   # out of the pit lane onto the fast line, at its exit
                self.path, self.s = "fast", self.exit + (self.s - self.pit.total)
                if self.pit_line is None:
                    self.lap_s = 0.0   # (the out lap does not count)
            elif not lead and self.s >= self.box:
                if prev < self.box:
                    self.s = self.box   # (the last step does not carry it past: beside the line it must stand exactly in its box)
                self.top, self.parked = 0.0, True   # (where it is: a car that was asked to come in after its box stops there, it does not jump back)
        else:
            tot = self.fast.total
            turns_in = not lead and self.top <= PIT_KMH + 3.0 and (prev < self.entry <= self.s or (self.s >= tot and prev < self.entry + tot <= self.s))   # (also when the same step crosses the line; too fast for the pit lane: it goes round and comes in next lap, a clamp there is a dead stop)
            if self.s >= tot:   # crossed the line
                self.s -= tot
                if self.laps:   # (the first crossing closes the out lap from the pits: not a lap)
                    lap = int(self.lap_s * 1000)
                self.laps += 1
                self.lap_s = 0.0
            if turns_in:   # the pit entry: it turns in
                self.path, self.s, self.top = "pit", 0.0, min(self.top, PIT_KMH)   # (it has braked before the entry: never above the pit lane speed inside)
        return lap

    def frame(self, kin, dt: float):
        """The packet fields of a real car for this step (ops/kinematics.py): wheel speeds, steer, rpm, gear... from the speed it has now and the bend under it."""
        line = self.pit if self.path == "pit" else self.fast
        v = self.top / 3.6
        a = (v - getattr(self, "_v", v)) / dt if dt > 0 else 0.0
        self._v = v
        return kin.step(dt, v, a, line.curvature(self.s), self.pitch())

    def pitch(self) -> float:
        """The slope under the car in radians, + = uphill, from 2 m behind to 2 m ahead on its line."""
        line = self.pit if self.path == "pit" else self.fast
        (x0, y0, z0, _), (x1, y1, z1, _) = line.at(self.s - 2.0), line.at(self.s + 2.0)
        run = math.hypot(x1 - x0, z1 - z0)
        return math.atan2(y1 - y0, run) if run > 0.5 else 0.0

    def pose(self):
        x, y, z, yaw, vel, norm = self._raw()
        dx, dz = self._seam_at()
        return x + dx, y, z + dz, yaw, vel, norm

    def _raw(self):
        line = self.pit if self.path == "pit" else self.fast
        x, y, z, yaw = line.at(self.s)
        if self.path == "pit" and self.box_offset:   # the lane line is the street: it slides sideways into the box over the last BOX_SLIDE m (ponytail: one offset per track, the box of this car is the middle of the pit line)
            k = self.box_offset * max(0.0, 1 - abs(self.s - self.box) / self.slide)
            x, z = x - k * math.cos(yaw), z + k * math.sin(yaw)
        if self.lateral:   # beside the line (same sign as the box: + = left); it eases back to 0 at LATERAL_MPS also after the pit entry, so there is no jump
            x, z = x - self.lateral * math.cos(yaw), z + self.lateral * math.sin(yaw)
        v = self.top / 3.6
        return x, y, z, yaw, (v * math.sin(yaw), 0.0, v * math.cos(yaw)), (self.s / line.total if line.closed else 0.0)


PIT_REFRESH = 2.0   # s between repeats of "I am in the pit lane": the manager forgets a yes after 4 s (racecontrol.PIT_EXEMPT_FOR)


class Link:
    """The website side (what the hub does), polled once a second in a thread so the 18 Hz loop never waits for it."""

    def __init__(self, base: str, server: int, bot: PaceBot, driver):
        self.base, self.server, self.bot, self.d = base.rstrip("/"), server, bot, driver
        self.want, self.cmd, self.stop, self.fails, self._warned = True, ("wait", 0.0), threading.Event(), 0, {}
        self._said, self._said_at, self._times = None, 0.0, 0   # the last pit report that got through, when, and how many times in a row
        # want: the session still says the bot is this server's pace car; cmd = (mode, kmh): one tuple so the loop never reads half of a change

    @property
    def mode(self):
        return self.cmd[0]

    @property
    def kmh(self):
        return self.cmd[1]

    def _warn(self, kind: str, msg: str):   # one line per change per endpoint, not one per second
        if msg != self._warned.get(kind):
            self._warned[kind] = msg
            print(f"pace bot: {kind}: {msg}", flush=True)

    def _get(self, path: str):
        with urllib.request.urlopen(f"{self.base}{path}", timeout=3) as r:
            return r.read()

    def poll_once(self):
        try:
            state = json.loads(self._get(f"/api/csp/state?server={self.server}"))
            pc = state.get("pacecar")
            cmd = (pc.get("mode", "wait"), float(pc.get("kmh") or 0)) if pc and pc.get("car") == self.d.session_id else ("wait", 0.0)
            self.cmd, self.fails, self._warned["state"] = cmd, 0, None   # (only an answer that was read whole counts as the website being there)
            self.want = state.get("pace_source", "bot") == "bot"   # (a manager that does not know the setting: the bot was deployed on purpose)
        except Exception as e:   # the website or the manager is down: it keeps its last order, and after 10 s without them it comes into the pits (the hub's lost link)
            self.fails += 1
            self._warn("state", str(e))
            if self.fails >= 10 and self.cmd[0] == "lead":
                self.cmd = ("in", 0.0)
        pit, since = int(self.bot.in_pit), time.monotonic() - self._said_at
        if since < 1.1 or (pit == self._said and (since < PIT_REFRESH - 0.1 if pit else self._times >= 3)):   # (the website drops, with a 204, a second report within 1 s and any over its ceiling: a "no" is said three times, then no more)
            return
        try:
            q = urllib.parse.urlencode({"server": self.server, "slot": self.d.session_id, "name": self.d.name, "pit": pit})
            self._get(f"/api/csp/pit?{q}")
            self._times = self._times + 1 if pit == self._said else 1
            self._said, self._said_at = pit, time.monotonic()   # (only what got through: a failed one is tried again at the next poll)
            self._warned["pit"] = None
        except Exception as e:
            self._warn("pit", str(e))

    def run(self):
        while not self.stop.is_set():
            self.poll_once()
            self.stop.wait(1.0)


def leads_from_grid(bot: PaceBot, mode: str, session_type: int, since: float | None, now: float, slot: int | None) -> bool:
    """Should the pace car take its grid slot? Only to lead the rolling start of a race that began (while connected) less than GRID_JOIN_S ago, still in its own box, with a known slot.
    A standing start ('wait') leaves it in the box: on the grid it would be a stopped car on the track."""
    return (mode == "lead" and session_type == fc.RACE and since is not None and now - since < GRID_JOIN_S and slot is not None
            and bot.in_pit and bot.parked and bot.s == bot.box)


def drive(d, bot: PaceBot, link: Link):
    """Until the server drops us."""
    t = time.monotonic()
    kin = kinematics.Kinematics()
    seen, since = d.new_sessions, None   # (`since`: when a session began while connected; a bot that joins a race already running never jumps to the grid)
    while link.want and not any(k == "closed" for _, k, _ in d.events):   # (not wanted any more = the session chose a real pace car or none: it leaves the server)
        now = time.monotonic()
        dt, t = now - t, now
        if d.new_sessions != seen:   # a new session: back to the box
            seen, since = d.new_sessions, now
            bot.reset()
        mode, kmh = link.cmd
        if leads_from_grid(bot, mode, d.session_type, since, now, d.grid_slot):   # a rolling start: the game had put the pace car on its grid slot (the manager gave it the pole) -- leading from the box, the field crossed the line before it and the formation was over in 20 s (staging, 2026-11-30)
            bot.grid(d.grid_slot)
        if mode == "lead" and bot.path == "fast":
            kmh = min(kmh, bot.corner_cap())   # (the corner speed of a pace car: the manager's pace is for the straights)
        lap = bot.step(dt, mode, kmh)
        x, y, z, yaw, vel, norm = bot.pose()
        d.set_speed(bot.top)
        d.pitch = bot.pitch()
        d.frame = bot.frame(kin, dt)
        d.place(x, y, z, norm, yaw, vel)
        d.update()
        if lap:
            d.lap(lap)
        time.sleep(max(0.0, 1 / HZ - (time.monotonic() - now)))


def load_lines(content: str, track: str, config: str, lines: str, tries: int = 4, box_offset: float = 0.0) -> "PaceBot":
    """Both lines of the track from ONE folder: the manager swaps the whole folder when a track is uploaded again, so if it changed while the two files were read (another inode, or gone) they are read again."""
    for i in range(tries):
        ai = find_ai(content, track, config, lines)
        try:
            before = os.stat(ai).st_ino
            bot = PaceBot(Spline.load(ai / "fast_lane.ai", True), Spline.load(ai / "pit_lane.ai", False), box_offset)
            if os.stat(ai).st_ino == before:
                return bot
        except FileNotFoundError:
            pass   # (swapped under our hands)
        time.sleep(0.5)
    raise FileNotFoundError(f"the lines of {track}/{config or '-'} keep changing")


class NoBox(Exception):
    """No known pit box for this slot on this track: the bot stays off the server rather than stand in the pit street."""


def load_box(pits_dir: str, track: str, config: str, slot: int) -> tuple[float, float]:
    """(x, z) of the box of `slot` from <pits_dir>/<track>/<config or ->.json (ops/extract_pits.py). The box of slot N is AC_PIT_N."""
    m = _CSP_TRACK.fullmatch(track or "")
    track = m.group(1) if m else track
    try:
        if any(p in (".", "..") or "/" in p or "\\" in p or "\0" in p for p in (track, config or "-")):
            raise ValueError("not a folder name")
        x, _, z = json.loads((Path(pits_dir) / track / f"{config or '-'}.json").read_text())[str(slot)]
        if not (math.isfinite(x) and math.isfinite(z)):
            raise ValueError("not a position")
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as e:
        raise NoBox(f"no pit box for slot {slot} of {track}/{config or '-'} ({type(e).__name__}): run ops/extract_pits.py") from None
    return float(x), float(z)


def wanted(base: str, server: int) -> bool | str:
    """Does the session want the bot on this server? Only a clear yes; the website or the manager being out is a no (it does not join a server it cannot be told about). A server that is not
    running (hibernated: nobody but the bot for the idle time) is a no too: the bot stays out and never keeps it awake; it joins again once a driver has woken it."""
    try:
        with urllib.request.urlopen(f"{base.rstrip('/')}/api/csp/state?server={server}", timeout=3) as r:
            st = json.loads(r.read())
            ok = st.get("pace_source", "bot") == "bot" and st.get("running", True) is not False
            return (str(st.get("pace_bot_car") or "") or True) if ok else False   # (a string: the car the session chose, to ask the server for)
    except Exception:
        return False


def cfg_value(lines: str, server: int, key: str) -> str | None:
    """A value of the server_cfg.ini the manager wrote (beside --lines), read afresh each time; None when it cannot be read or has no such line."""
    if not lines:
        return None
    try:
        text = (Path(lines).parent / "instances" / str(server) / "cfg" / "server_cfg.ini").read_text(errors="replace")
    except OSError:
        return None
    return next((ln[len(key) + 1:].strip() for ln in text.splitlines() if ln.startswith(key + "=")), None)


def server_cars(lines: str, server: int) -> list[str]:
    """The cars this server offers now (CARS of the cfg the manager wrote); [] when it cannot be read."""
    return (cfg_value(lines, server, "CARS") or "").split(";") if cfg_value(lines, server, "CARS") else []


def server_password(lines: str, server: int, fallback: str) -> str:
    """The password the server asks for NOW (the cfg), so a changed one never leaves the bot outside; --password only when the cfg cannot be read."""
    pw = cfg_value(lines, server, "PASSWORD")
    return fallback if pw is None else pw


def join(args, asked: str):
    """Into the server with the car asked for; with no slot for it, with any other car the server offers."""
    first = asked or args.car
    cars = list(dict.fromkeys([first, *(c for c in server_cars(args.lines, args.server) if c)]))
    for car in cars:
        try:
            return fc.FakeDriver(args.host, args.port, guid=args.guid, name=args.name, car=car, password=server_password(args.lines, args.server, args.password),
                                 tyre=args.tyre if car == args.car else "").connect()   # (--tyre is a compound of --car only)
        except fc.Refused as e:
            if str(e) != "no slots available" or car == cars[-1]:
                raise


def serve(args):
    delay = 2.0
    while True:
        if not (asked := wanted(args.base, args.server)):   # off or a real pace car: stays out, and looks again in a while
            time.sleep(10)
            continue
        try:
            d = join(args, asked if isinstance(asked, str) else "")
            d.lights = True   # a pace car always has its headlights on (the others see it from far away)
            link = None
            try:
                bot = load_lines(args.content, d.track, d.track_config, args.lines, box_offset=args.box_offset)
                pits = args.pits or (str(Path(args.lines).parent / "pace_pits") if args.lines else "")
                try:
                    bot.use_box(*load_box(pits, d.track, d.track_config, d.session_id))
                except ValueError as e:
                    raise NoBox(str(e)) from None
                link = Link(args.base, args.server, bot, d)
                threading.Thread(target=link.run, daemon=True).start()
                print(f"pace bot in slot {d.session_id} on {d.track}/{d.track_config}", flush=True)
                delay = 2.0
                drive(d, bot, link)
            finally:
                if link:
                    link.stop.set()
                d.disconnect()
        except NoBox as e:
            print(f"pace bot: {e}", flush=True)
            time.sleep(NO_BOX_WAIT)
            continue
        except (OSError, ConnectionError, fc.Refused, FileNotFoundError, ValueError) as e:
            print(f"pace bot: {e}; again in {delay:.0f} s", flush=True)
        time.sleep(delay)
        delay = min(delay * 2, 60.0)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, required=True, help="the server's game TCP port")
    ap.add_argument("--guid", type=int, required=True, help="the pace car's SteamID (the manager's pace_steam_id; must be in the entry list)")
    ap.add_argument("--name", default="Pace Car")
    ap.add_argument("--car", default="bmw_m3_e30")
    ap.add_argument("--tyre", default="", help="SHORT_NAME of a tyre compound of the car (data/tyres.ini): without it the other drivers see the car with no wheels")
    ap.add_argument("--box-offset", type=float, default=0.0, help="unused when the box comes from --pits (kept so that the running services still start)")
    ap.add_argument("--pits", default="", help="the pit boxes (ops/extract_pits.py); default: pace_pits beside --lines")
    ap.add_argument("--password", default=os.environ.get("PACE_PASSWORD", ""), help="better as the PACE_PASSWORD variable: a command line is readable by every user of the machine")
    ap.add_argument("--server", type=int, required=True, help="the server id on the website")
    ap.add_argument("--base", required=True, help="the website, e.g. https://www.oppenpaddockracing.site")
    ap.add_argument("--lines", default="", help="the manager's <data_dir>/pace_lines: the lines kept when a track is uploaded")
    ap.add_argument("--content", default="", help="the server's content folder (when its tracks keep an ai/ folder)")
    serve(ap.parse_args())
