"""A racing driver without the game: a fake driver (ops/fake_client.py) that drives the track's own AI line like a traffic bot would: it slows for the corners (the line's curvature, braking
early enough), follows the car in front instead of driving through it, and makes pit stops in its box. It joins the race like anyone (its Steam ID is in the entry list) and has its headlights on.

The movement is ops/pace_bot.py's `PaceBot` (line, pit lane, box, smooth braking); this adds the decision of how fast to go and when to stop.

    python3 ops/race_bot.py --host 127.0.0.1 --port 9600 --lines <dir> --bots 76561198000000021:Rival1:160 76561198000000022:Rival2:150 [--pit-every 300 --stop 25]

ponytail: pit stops share the middle of the pit lane (give each bot its own box with PaceBot.use_box or two will stop in the same place), in the pit lane it does not follow; one pace per bot (km/h on a straight, a skill), corner speed from the line's own curvature with one grip number, no overtaking (it queues behind a slower car), no contact, the same
box for the pit stop as the pace car (the middle of the pit lane, or its own with `use_box`).
"""
from __future__ import annotations

import argparse
import os
import importlib.util
import math
import sys
import threading
import time
from pathlib import Path

_spec = importlib.util.spec_from_file_location("pace_bot", Path(__file__).resolve().parent / "pace_bot.py")
pb = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("pace_bot", pb)
_spec.loader.exec_module(pb)
fc = pb.fc
_g = importlib.util.spec_from_file_location("ghosts", Path(__file__).resolve().parent / "ghosts.py")   # (the same way: this script runs alone beside its neighbours)
gh = importlib.util.module_from_spec(_g)
sys.modules.setdefault("ghosts", gh)
_g.loader.exec_module(gh)

A_LAT, A_BRAKE, A_UP = 18.0, 8.0, 6.0   # m/s²: grip in a corner, braking and acceleration a driver uses (a road car on slicks would do more; this is a comfortable race pace)
GAP_MIN, GAP_FAR = 12.0, 260.0          # m: the gap it keeps to the car in front, and the distance at which it starts to care (a car at rest ahead needs ~190 m to brake from 200 km/h)
SAMPLE_M = 2.0   # m between the samples of the speed profile: a bend narrower than the 6 m window of its curvature must not fall between two samples (london_redux: 5 m let a 82 km/h hairpin through at 107)
SIDE_M = 2.2             # m: cars further apart than this sideways do not block each other (it can pass in the gap beside)
PASS_M, PASS_DV = 45.0, 8.0   # it moves over when a car is within PASS_M ahead and at least PASS_DV km/h slower; it comes back once the car is behind
PASS_SIDE = 2.6          # m off the line while passing (the cars of AC are ~2 m wide, the lane of a track ~10 m)
YELLOW_FACTOR = 0.7      # of the pace under a yellow: a driver lifts and does not pass
PASS_MAX_CURV = 0.006    # 1/m: a pass starts only where the line is nearly straight over the next 75 m (radius over ~170 m)
OBSTACLE_KMH = 25.0   # a car slower than this is an obstacle: it may be passed under a yellow / VSC / FCY
A_EMERG, TTC_EMERG_S = 13.0, 2.0   # m/s²: what a car brakes at when it must (1.3 g), and the time to reach the car in front below which it does
CHOP_S = 1.5   # s of closing speed it leaves to a car coming up from behind before it moves over in front of it
LEVEL_M = 3.0   # m of height from which another car is on another level (bridge / tunnel)
NOSE_M, NOSE_SIDE_M = 8.0, 2.3   # a car this close ahead of the nose and this near the line of travel makes it slow down below that car's speed
RELEASE_S = 5.0   # ... or this many seconds away at its speed
RELEASE_M = 30.0   # m: a car coming down the pit lane this close before a box has the right of way over the one that wants to leave it
RACE_SLIDE_M = 8.0   # m over which a race bot turns into its box
EXIT_WATCH_M, EXIT_GAP_S = 60.0, 4.0   # it starts looking at the track this far before the pit exit, and wants this many seconds of free track behind the exit
JOIN_M = 12.0            # m of the car beside it that it still sees when it is coming back to its line


class RaceState:
    """What the race director shows: the flag and the pace of a VSC/FCY (`/api/csp/state`), polled once a second in a thread so the 18 Hz loop never waits. Without a website: always green."""

    def __init__(self, base: str = "", server: int = 0):
        self.base, self.server, self.flag, self.pace_kmh, self.stop = base.rstrip("/"), server, "green", 0.0, threading.Event()
        self.raw: dict = {}   # the whole state the hub reads (what a driver's screen shows: the pace car, the hold of the start, the caution...)
        self.free_pass = None   # the car (its slot) the caution gives the free pass to: it passes the pace car on the outside and goes to the back of the line
        self.pace_car_kmh = 0.0
        self.pace_car_id = None   # the slot of the pace car
        self.pace_lead = False   # the pace car is out leading the field (a formation lap, a caution): nobody passes it unless the director says so

    def poll_once(self):
        try:
            with pb.urllib.request.urlopen(f"{self.base}/api/csp/state?server={self.server}", timeout=3) as r:
                st = pb.json.loads(r.read())
            self.flag, self.pace_kmh = st.get("flag") or "green", float(st.get("pace_kmh") or 0)
            self.raw, self.pace_lead = st, (st.get("pacecar") or {}).get("mode") == "lead"
            self.free_pass, self.pace_car_kmh, self.pace_car_id = (st.get("caution") or {}).get("free_pass"), float((st.get("pacecar") or {}).get("kmh") or 0), (st.get("pacecar") or {}).get("car")
        except Exception:   # noqa: BLE001 - the website being out leaves the last flag (a green after a yellow would be the worse mistake)
            pass

    def run(self):
        while self.base and not self.stop.is_set():
            self.poll_once()
            self.stop.wait(1.0)


def speed_profile(line, pace_kmh: float):
    """km/h the line allows every SAMPLE_M metres: the corner speed (grip / curvature) and, from the next corner backwards, the speed it must have to brake for it at A_BRAKE."""
    n = max(2, int(line.total / SAMPLE_M))
    ds = line.total / n
    v = []
    for i in range(n):
        k = abs(line.curvature(i * ds + ds / 2))   # the same 6 m window the packet's steer and wheel speeds use: a one-segment kink of the .ai line (a few degrees in 5 m) counts as the bend it looks like
        v.append(min(pace_kmh / 3.6, math.sqrt(A_LAT / max(k, 1e-4))))
    for _ in range(2):   # (two laps: the braking for the first corner starts before the line)
        for i in range(n * 2 - 1, -1, -1):
            j = i % n
            v[j] = min(v[j], math.sqrt(v[(j + 1) % n] ** 2 + 2 * A_BRAKE * ds))
    return [x * 3.6 for x in v]


ON_TRACK_M = 3.0   # a car of the pit lane line that is this close to the fast line is on the track (the entry and exit of a pit lane run along the racing line: Imola's for 1.7 km)


def fast_pos_of(o: "RaceBot"):
    """(distance along the fast line, metres to its left) of a car: its own for a car on the track; for a car of the pit lane that is on the track's width the nearest point of the fast line and lateral None (= it fills the width); None for one in its box or in the lane beside the track."""
    b = o.bot
    if b.path == "fast":
        return b.s, b.lateral
    x, _, z, *_ = b.pose()
    pts, n = b.fast.pts, len(b.fast.pts)
    hint = getattr(b, "_fs_hint", None)
    idx = range(n) if hint is None else ((hint + k) % n for k in range(-60, 61))
    best = min(idx, key=lambda k: (pts[k][0] - x) ** 2 + (pts[k][2] - z) ** 2)
    if math.hypot(pts[best][0] - x, pts[best][2] - z) > ON_TRACK_M:
        b._fs_hint = None
        return None
    b._fs_hint = best
    s = b.fast.cum[best]
    lx, _, lz, yaw = b.fast.at(s)
    return s, None   # a car of the pit lane on the track's width: its connector crosses the racing line (Mugello: from 3 m on one side to 2 m on the other in 25 m), so for the others it is in every lane at once: they queue behind it, they do not pass it


def fast_s_of(o: "RaceBot"):
    p = fast_pos_of(o)
    return None if p is None else p[0]


class RaceBot:
    def __init__(self, bot: "pb.PaceBot", pace_kmh: float = 150.0, pit_every_s: float = 0.0, stop_s: float = 25.0, state: "RaceState | None" = None):
        self.bot, self.pace, self.pit_every, self.stop_s = bot, pace_kmh, pit_every_s, stop_s
        self.state = state or RaceState()
        self.clock, self.release_at = 0.0, 0.0   # s since the race start was announced / when this driver lets the brake go (0 = no start to wait for: a mid-race join)
        self.jump_s = 0.0   # a driver who anticipates the lights: seconds BEFORE the lights it already moves (the false start; 0 = an honest one)
        self.reaction_s = 0.3   # how long after the lights an honest driver takes to go (a person: 0.15-0.45 s; set it per bot)
        self.moved_at = None   # race clock second at which it first moved on the grid (None until then)
        self.passes = 0   # overtakes finished (the car it was passing is behind)
        self._passing = None
        self.limit = speed_profile(bot.fast, pace_kmh)
        bot.up, bot.down = A_UP * 3.6, A_BRAKE * 3.6
        bot.slide = RACE_SLIDE_M   # (cars of the pit lane park 6 m apart: it must not be sideways before it passes the box of the one in front)
        self.want_pit, self.since_pit, self.stopped_for = False, 0.0, 0.0
        self.pits = 0
        self.emergency = False
        self.car_id = None   # its slot on the server (what the caution's free pass names)
        self.brake_k = 1.0   # how hard this driver brakes against the standard (a test of a car that brakes twice as hard as the others expect)

    def start_race(self, wait_s: float, grid_slot: int | None = None):
        """A standing start: back on its grid place, the brake held until `wait_s` s (the countdown the server runs, the lights) plus its reaction minus what it anticipates."""
        if grid_slot is not None:
            self.bot.grid(grid_slot)
        self._passing, self.want_pit, self.moved_at = None, False, None
        self.clock, self.release_at = 0.0, max(0.0, wait_s + self.reaction_s - self.jump_s)

    def reset(self):
        """A new session: the bot is back in its box (PaceBot.reset) and a stop that was under way is forgotten."""
        self.bot.reset()
        self._passing = None
        self.want_pit, self.since_pit, self.stopped_for = False, 0.0, 0.0

    @property
    def kmh(self) -> float:
        return self.bot.top

    def has_free_pass(self) -> bool:
        """The caution names this car for the free pass: the one lapped car that goes on past the pace car, out of the line, to the back of it."""
        return self.car_id is not None and self.state.free_pass == self.car_id and self.state.pace_lead

    def target(self, others) -> float:
        """The speed it wants now: the pace, the corner, and the car in front (never closer than GAP_MIN: it adapts to its speed and eases off when it is near)."""
        b = self.bot
        i, n = int(b.s / b.fast.total * len(self.limit)), len(self.limit)
        v = min(self.pace, self.limit[i % n], self.limit[(i + 1) % n]) if b.path == "fast" else pb.PIT_KMH   # (the next sample too: the one it is in may be above what the next corner needs)
        self.emergency = False
        st = self.state
        flag = st.flag
        if b.path == "fast" and flag in ("vsc", "fcy"):
            v = min(v, st.pace_kmh * 0.97 if st.pace_kmh else self.pace * 0.5)   # (a little under the pace: the delta the hub measures must stay positive; no pace read yet: slow, never full speed)
        elif b.path == "fast" and flag in ("yellow", "checkered"):
            v = min(v, self.pace * YELLOW_FACTOR) if not self.has_free_pass() else min(v, max(self.state.pace_car_kmh, 80.0) * 1.3)   # (the free pass car goes faster than the pace car: it has to get past it)
        if b.path == "pit" and not self.want_pit and not b.parked:   # leaving the pit lane: it waits at the exit for a gap in the cars coming down the track (a car in the pits has no right of way)
            to_exit = b.merge_s - b.s   # (it waits where the lane joins the track's width, not at its very end: from there it would be a stopped car on the racing line)
            if to_exit < EXIT_WATCH_M and any(0 < (b.exit - o.bot.s) % b.fast.total < EXIT_GAP_S * max(o.kmh, 60.0) / 3.6 + 30.0 for o in others if o is not self and o.bot.path == "fast"):
                v = min(v, math.sqrt(2 * A_BRAKE * max(0.0, to_exit - 4.0)) * 3.6)   # (it brakes to stand 4 m short of the exit)
        bx, by, bz, byaw, *_ = b.pose()
        for o in others:   # the last word is the real distance: a car close ahead of the nose, whatever lane or line each one thinks it is on, is slowed down for (it is what stops the cases the bookkeeping above does not see)
            if o is self or (o.bot.parked and o.bot.in_pit):
                continue
            ox, oy, oz, *_ = o.bot.pose()
            if abs(oy - by) > LEVEL_M:
                continue   # (a car on the bridge above or the tunnel below is no car ahead: a track that crosses itself, Suzuka, Chicago)
            dx, dz = ox - bx, oz - bz
            ahead, side = dx * math.sin(byaw) + dz * math.cos(byaw), abs(dx * math.cos(byaw) - dz * math.sin(byaw))
            if 0.0 < ahead < NOSE_M and side < NOSE_SIDE_M:
                v = min(v, o.kmh * 0.7)
        for o in others:
            if o is self or (b.path == "pit" and (o.bot.path != "pit" or o.bot.parked)):   # (in the pit lane: only the other cars moving in it; one standing in its box is beside the lane)
                continue
            if b.path == "fast":
                pos = fast_pos_of(o)   # (a car of the pit lane that is on the track counts as a slow car on it)
                if pos is None:
                    continue
                os_, olat = pos
                if olat is None:
                    olat = b.lateral   # (a pit car on the track fills the width)
            else:
                os_, olat = o.bot.s, o.bot.lateral
            gap = (os_ - b.s) % b.fast.total if b.path == "fast" else os_ - b.s
            if b.path == "fast" and min(abs(olat - b.lateral), abs(olat - b.lateral_goal)) > SIDE_M:
                continue   # (it is passing in the gap beside that car, and it is not on its way into that car's lane: it does not queue behind it, not even once it is alongside)
            if 0 < gap < GAP_FAR:   # (a car just ahead; one that is behind is no business of ours)
                if b.path == "fast" and self.kmh > o.kmh and gap / max((self.kmh - o.kmh) / 3.6, 0.1) < TTC_EMERG_S:
                    self.emergency = True   # (it closes on that car faster than the normal braking can take care of: a driver brakes as hard as the car allows)
                free = max(0.0, gap - GAP_MIN)   # the speed from which it can still brake to the other's speed within the free gap (and to a stop beside it if it is at rest)
                v = min(v, math.sqrt((o.kmh / 3.6) ** 2 + 2 * A_BRAKE * free) * 3.6 if free else o.kmh * 0.9)
        return v

    def _lane_busy(self, side: float, others) -> bool:
        """Is there a car (on the fast line, near us along it) that is on that lateral place now or is moving to it?"""
        b = self.bot
        for o in others:
            pos = None if o is self else fast_pos_of(o)   # (a car of the pit lane that is on the track's width counts: its entry and exit run along the racing line)
            if pos is None:
                continue
            os_, lat = pos
            gap = (os_ - b.s + b.fast.total / 2) % b.fast.total - b.fast.total / 2   # (signed: + ahead, - behind)
            if lat is None:
                if abs(gap) < JOIN_M * 1.5:
                    return True   # (a pit car on the track fills it: no lane is free beside it)
                continue
            if gap < 0 and getattr(o, "_passing", None) is self and abs(o.bot.lateral_goal - side) < SIDE_M:
                return True   # (that car is passing US on that side, from however far behind: we do not swing over into the lane it has chosen)
            reach = JOIN_M * 1.5 + (max(0.0, (o.kmh - self.kmh) / 3.6) * CHOP_S if gap < 0 else 0.0)   # (a car coming up from behind fast needs more room than 18 m: the bot must not cut in front of it)
            if -reach < gap < JOIN_M * 1.5 and (abs(lat - side) < SIDE_M or abs(o.bot.lateral_goal - side) < SIDE_M):
                return True
        return False

    def _back_to_line(self, others):
        """Back to the line only when nobody is on it beside us; else it keeps its place until the lane is free (a yellow must not push a car into the one beside it)."""
        if not self._lane_busy(0.0, others) or abs(self.bot.lateral) < SIDE_M / 2:
            self.bot.lateral_goal = 0.0
        else:
            self.bot.lateral_goal = self.bot.lateral

    def _release_blocked(self, others) -> bool:
        """Is a moving car of the pit lane about to pass this box (it is within RELEASE_M before it, or just beside it)? Then the one in the box does not pull out in front of it."""
        b = self.bot
        return any(o is not self and o.bot.path == "pit" and not o.bot.parked and -4.0 < b.box - o.bot.s < max(RELEASE_M, o.kmh / 3.6 * RELEASE_S) for o in others)

    def _obstacle_ahead(self, others) -> bool:
        """Is the nearest car ahead on our line one that is stopped or crawling (it is in the way, whatever the flag)?"""
        b = self.bot
        best = None
        for o in others:
            pos = None if o is self else fast_pos_of(o)
            if pos is None or pos[1] is None or abs(pos[1] - b.lateral) >= SIDE_M:
                continue
            gap = (pos[0] - b.s) % b.fast.total
            if 0 < gap < PASS_M * 3 and (best is None or gap < best[0]):
                best = (gap, o)
        return best is not None and best[1].kmh < OBSTACLE_KMH

    def decide_pass(self, others):
        """Moves over to the side when a clearly slower car is just ahead (never under a yellow, a VSC/FCY or in the pit lane) and back to the line once it is behind."""
        b = self.bot
        flag = self.state.flag
        neutral = (flag in ("yellow", "vsc", "fcy") or self.state.pace_lead) and not self.has_free_pass()   # (no passing... except round a car that is stopped or crawling: the steward's judge does not count that as a pass either, and a field that waits behind it until the green is a race that never moves)
        if neutral and not (self._passing is not None and self._passing.kmh < OBSTACLE_KMH) and not self._obstacle_ahead(others):
            neutral_block = True
        else:
            neutral_block = False
        if b.path != "fast" or self.want_pit or flag == "checkered" or neutral_block:   # (nor on its way into the pits: it would be sideways at the entry)
            self._passing = None
            if b.path == "fast":
                self._back_to_line(others)
            else:
                b.lateral_goal = 0.0
            return
        if self._passing is not None:
            o = self._passing
            os_ = fast_s_of(o) if o in others else None
            gap = 0.0 if os_ is None else (os_ - b.s + b.fast.total / 2) % b.fast.total - b.fast.total / 2   # (signed: + ahead, - behind)
            bend = max(abs(b.fast.curvature(b.s + d)) for d in (0.0, 20.0, 40.0)) > PASS_MAX_CURV * 2
            closing = max(0.0, (self.kmh - o.kmh) / 3.6)
            if os_ is None or gap > max(PASS_M * 2, PASS_M + closing * 1.5 + 15.0) or (bend and gap > 0):   # (the same reach it started with, plus a margin: a pass started at 130 m against a stopped car must not abort at 90 and start again)   # (it went into the pits, left, pulled away, or a bend is coming before it got by: no pass was made)
                self._passing = None
                self._back_to_line(others)
            elif gap < -JOIN_M * 1.5:
                self._passing = None
                self.passes += 1
                self._back_to_line(others)
            else:
                lat = fast_pos_of(o)[1]
                if gap > 0 and b.lateral_goal and lat is not None and abs(lat - b.lateral_goal) < SIDE_M:
                    other = -b.lateral_goal
                    if not self._lane_busy(other, others):
                        b.lateral_goal = other
            return
        free = self.has_free_pass()
        if abs(b.lateral) > SIDE_M / 2:   # still off the line from the last one: first back, then it looks again
            self._back_to_line(others)
            return
        if max(abs(b.fast.curvature(b.s + d)) for d in (0.0, 25.0, 50.0, 75.0)) > PASS_MAX_CURV:   # (a driver starts a pass on a straight or in a braking zone, not in the middle of a bend)
            return
        seen = [(fast_pos_of(o), o) for o in others if o is not self and not (free and getattr(o, "cid", None) != self.state.pace_car_id)]   # (the free pass car goes past the pace car ONLY: the cars of the line, bots or humans, it queues behind)
        for (os_, lat), o in sorted(((q, o) for q, o in seen if q is not None), key=lambda t: (t[0][0] - b.s) % b.fast.total):   # nearest ahead first
            gap = (os_ - b.s) % b.fast.total
            if lat is None:
                if 0 < gap < PASS_M:
                    return   # (a pit car on the track: it queues behind it)
                continue
            if gap == 0 or abs(lat - b.lateral) >= SIDE_M:
                continue   # (a car beside us, or in another lane, is not in our way: the next one may be)
            closing = max(0.0, (self.kmh - o.kmh) / 3.6)
            if neutral and o.kmh >= OBSTACLE_KMH:
                return
            if 0 < gap < PASS_M + closing * 1.5 and self.kmh - o.kmh >= -1.0 and o.kmh < self.pace - PASS_DV:   # (the faster the closing, the sooner it must start moving over)
                side = PASS_SIDE if lat + o.bot.lateral_goal <= 0 else -PASS_SIDE   # (where that car is going: it may be moving over to pass somebody)   # (the opposite of where that car is; left by default)
                if self._lane_busy(side, others):
                    side = -side
                    if self._lane_busy(side, others):
                        return   # (no room on either side: it stays behind)
                b.lateral_goal, self._passing = side, o
            return   # (only the nearest car ahead is looked at)

    def step(self, dt: float, others=()):
        """One step; returns the lap time in ms when the line was crossed. The pit stop: after `pit_every` s of driving it comes in, waits `stop_s` s in its box and goes on."""
        b = self.bot
        self.clock += dt
        if self.clock < self.release_at and not b.in_pit:   # the brake is still on: the lights have not gone out (or the driver has not reacted yet)
            return b.step(dt, "wait", 0.0)
        if self.moved_at is None and self.release_at:
            self.moved_at = self.clock   # (the first step it is allowed to move: for a jump start this is BEFORE the lights, which the manager's judge must see)
        if not b.in_pit:
            self.since_pit += dt
            self.want_pit = self.pit_every > 0 and self.since_pit >= self.pit_every
        elif b.parked and self.want_pit:
            self.stopped_for += dt
            if self.stopped_for >= self.stop_s:
                self.want_pit, self.since_pit, self.stopped_for = False, 0.0, 0.0
                self.pits += 1
        if b.in_pit and b.parked and not self.want_pit and self._release_blocked(others):   # (a car in the lane is coming up to this box: unsafe release, it waits; after the stop timer, which is what lets it go)
            return b.step(dt, "wait", 0.0)
        self.decide_pass(others)
        mode = "in" if self.want_pit else "lead"
        goal = max(0.1, self.target(others))
        b.down = (A_EMERG if self.emergency else A_BRAKE) * self.brake_k * 3.6   # (the comfortable braking of the pace, the hard one only when the gap to the car in front is closing too fast)
        return b.step(dt, mode, goal)   # (never 0: PaceBot reads a 0 «in» as «go in at the pit speed», through the car in front)


def drive_field(drivers: list, racers: list[RaceBot], stop: threading.Event, wait_s: float = 30.0):
    """One loop for every bot of the process (each its own connection): they see each other, which is what the following needs."""
    t = time.monotonic()
    kins = [pb.kinematics.Kinematics() for _ in racers]
    seen: dict = {}   # the cars of other processes (the pace car, humans) as ghosts: the bots follow and queue behind them like behind any car
    while not stop.is_set():
        now = time.monotonic()
        dt, t = now - t, now
        field = racers + gh.update(seen, drivers, racers[0].bot.fast, racers[0].bot.pit, now)
        for d, r, kin in zip(drivers, racers, kins):
            if d.new_sessions != getattr(d, "_seen", d.new_sessions):
                if d.session_type == fc.RACE and d.grid_slot is not None:   # a race: on its grid place, brake held for the countdown of the server (WAIT_TIME), then the lights
                    r.start_race(wait_s, d.grid_slot)
                else:
                    r.reset()
            d._seen = d.new_sessions
            r.car_id = d.session_id
            lap = r.step(dt, field)
            x, y, z, yaw, vel, norm = r.bot.pose()
            d.set_speed(r.bot.top)
            d.pitch = r.bot.pitch()
            d.frame = r.bot.frame(kin, dt)
            d.place(x, y, z, norm, yaw, vel)
            d.update()
            if lap:
                d.lap(lap)
        time.sleep(max(0.0, 1 / pb.HZ - (time.monotonic() - now)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9600)
    ap.add_argument("--lines", default="")
    ap.add_argument("--content", default="")
    ap.add_argument("--bots", nargs="+", required=True, help="guid:name:pace_kmh[:jump_ms[:reaction_ms]]  jump_ms = how long BEFORE the lights it already moves (a false start); reaction_ms = how long after them it goes")
    ap.add_argument("--wait-time", type=float, default=30.0, help="the server's WAIT_TIME for the race: the countdown the cars stand on the grid")
    ap.add_argument("--car", default="bmw_m3_e30")
    ap.add_argument("--password", default=os.environ.get("PACE_PASSWORD", ""), help="better as the PACE_PASSWORD variable: a command line is readable by every user of the machine")
    ap.add_argument("--base", default="", help="the website: the bots then obey its flag (yellow, VSC, FCY)")
    ap.add_argument("--server", type=int, default=0, help="the server id on the website")
    ap.add_argument("--pit-every", type=float, default=0.0)
    ap.add_argument("--stop", type=float, default=25.0)
    a = ap.parse_args()
    drivers, racers = [], []
    stop = threading.Event()
    state = RaceState(a.base, a.server)
    threading.Thread(target=state.run, daemon=True).start()
    try:
        for spec in a.bots:
            guid, name, kmh, *extra = spec.split(":")
            d = fc.FakeDriver(a.host, a.port, guid=int(guid), name=name, car=a.car, password=a.password).connect()
            drivers.append(d)   # (in the list at once: if the next one fails, `finally` closes this one)
            d.lights = True
            bot = pb.load_lines(a.content, d.track, d.track_config, a.lines)
            bot.grid(len(drivers) - 1)   # (each on its own grid place)
            racers.append(RaceBot(bot, float(kmh), a.pit_every, a.stop, state))
            if extra and extra[0]:
                racers[-1].jump_s = float(extra[0]) / 1000
            if len(extra) > 1 and extra[1]:
                racers[-1].reaction_s = float(extra[1]) / 1000
        drive_field(drivers, racers, stop, a.wait_time)
    except KeyboardInterrupt:
        pass
    finally:
        state.stop.set()
        for d in drivers:
            d.disconnect()


if __name__ == "__main__":
    main()
