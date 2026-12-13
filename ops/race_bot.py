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

A_LAT, A_BRAKE, A_UP = 18.0, 8.0, 6.0   # m/s²: grip in a corner, braking and acceleration a driver uses (a road car on slicks would do more; this is a comfortable race pace)
GAP_MIN, GAP_FAR = 12.0, 260.0          # m: the gap it keeps to the car in front, and the distance at which it starts to care (a car at rest ahead needs ~190 m to brake from 200 km/h)
SAMPLE_M = 5.0
SIDE_M = 1.8             # m: cars further apart than this sideways do not block each other (it can pass in the gap beside)
PASS_M, PASS_DV = 45.0, 8.0   # it moves over when a car is within PASS_M ahead and at least PASS_DV km/h slower; it comes back once the car is behind
PASS_SIDE = 2.6          # m off the line while passing (the cars of AC are ~2 m wide, the lane of a track ~10 m)
YELLOW_FACTOR = 0.7      # of the pace under a yellow: a driver lifts and does not pass
PASS_MAX_CURV = 0.006    # 1/m: a pass starts only where the line is nearly straight over the next 75 m (radius over ~170 m)
JOIN_M = 12.0            # m of the car beside it that it still sees when it is coming back to its line


class RaceState:
    """What the race director shows: the flag and the pace of a VSC/FCY (`/api/csp/state`), polled once a second in a thread so the 18 Hz loop never waits. Without a website: always green."""

    def __init__(self, base: str = "", server: int = 0):
        self.base, self.server, self.flag, self.pace_kmh, self.stop = base.rstrip("/"), server, "green", 0.0, threading.Event()

    def poll_once(self):
        try:
            with pb.urllib.request.urlopen(f"{self.base}/api/csp/state?server={self.server}", timeout=3) as r:
                st = pb.json.loads(r.read())
            self.flag, self.pace_kmh = st.get("flag") or "green", float(st.get("pace_kmh") or 0)
        except Exception:   # noqa: BLE001 - the website being out leaves the last flag (a green after a yellow would be the worse mistake)
            pass

    def run(self):
        while self.base and not self.stop.is_set():
            self.poll_once()
            self.stop.wait(1.0)


def speed_profile(line, pace_kmh: float):
    """km/h the line allows every SAMPLE_M metres: the corner speed (grip / curvature) and, from the next corner backwards, the speed it must have to brake for it at A_BRAKE."""
    n = max(2, int(line.total / SAMPLE_M))
    yaws = [line.at(i * line.total / n)[3] for i in range(n)]
    ds = line.total / n
    v = []
    for i in range(n):
        d = (yaws[(i + 1) % n] - yaws[i] + math.pi) % (2 * math.pi) - math.pi
        v.append(min(pace_kmh / 3.6, math.sqrt(A_LAT / max(abs(d) / ds, 1e-4))))
    for _ in range(2):   # (two laps: the braking for the first corner starts before the line)
        for i in range(n * 2 - 1, -1, -1):
            j = i % n
            v[j] = min(v[j], math.sqrt(v[(j + 1) % n] ** 2 + 2 * A_BRAKE * ds))
    return [x * 3.6 for x in v]


class RaceBot:
    def __init__(self, bot: "pb.PaceBot", pace_kmh: float = 150.0, pit_every_s: float = 0.0, stop_s: float = 25.0, state: "RaceState | None" = None):
        self.bot, self.pace, self.pit_every, self.stop_s = bot, pace_kmh, pit_every_s, stop_s
        self.state = state or RaceState()
        self.passes = 0   # overtakes finished (the car it was passing is behind)
        self._passing = None
        self.limit = speed_profile(bot.fast, pace_kmh)
        bot.up, bot.down = A_UP * 3.6, A_BRAKE * 3.6
        self.want_pit, self.since_pit, self.stopped_for = False, 0.0, 0.0
        self.pits = 0

    def reset(self):
        """A new session: the bot is back in its box (PaceBot.reset) and a stop that was under way is forgotten."""
        self.bot.reset()
        self._passing = None
        self.want_pit, self.since_pit, self.stopped_for = False, 0.0, 0.0

    @property
    def kmh(self) -> float:
        return self.bot.top

    def target(self, others) -> float:
        """The speed it wants now: the pace, the corner, and the car in front (never closer than GAP_MIN: it adapts to its speed and eases off when it is near)."""
        b = self.bot
        i, n = int(b.s / b.fast.total * len(self.limit)), len(self.limit)
        v = min(self.pace, self.limit[i % n], self.limit[(i + 1) % n]) if b.path == "fast" else pb.PIT_KMH   # (the next sample too: the one it is in may be above what the next corner needs)
        st = self.state
        flag = st.flag
        if b.path == "fast" and flag in ("vsc", "fcy"):
            v = min(v, st.pace_kmh * 0.97 if st.pace_kmh else self.pace * 0.5)   # (a little under the pace: the delta the hub measures must stay positive; no pace read yet: slow, never full speed)
        elif b.path == "fast" and flag in ("yellow", "checkered"):
            v = min(v, self.pace * YELLOW_FACTOR)
        for o in others:
            if o is self or o.bot.path != b.path or (b.path == "pit" and o.bot.parked):   # (a car standing in its box is beside the lane: the ones going by do not queue behind it)
                continue
            gap = (o.bot.s - b.s) % b.fast.total if b.path == "fast" else o.bot.s - b.s
            if b.path == "fast" and abs(o.bot.lateral - b.lateral) > SIDE_M:
                continue   # (it is passing in the gap beside that car: it does not queue behind it, not even once it is alongside)
            if 0 < gap < GAP_FAR:   # (a car just ahead; one that is behind is no business of ours)
                free = max(0.0, gap - GAP_MIN)   # the speed from which it can still brake to the other's speed within the free gap (and to a stop beside it if it is at rest)
                v = min(v, math.sqrt((o.kmh / 3.6) ** 2 + 2 * A_BRAKE * free) * 3.6 if free else o.kmh * 0.9)
        return v

    def _lane_busy(self, side: float, others) -> bool:
        """Is there a car (on the fast line, near us along it) that is on that lateral place now or is moving to it?"""
        b = self.bot
        for o in others:
            if o is self or o.bot.path != "fast":
                continue
            gap = (o.bot.s - b.s + b.fast.total / 2) % b.fast.total - b.fast.total / 2   # (signed: + ahead, - behind)
            if abs(gap) < JOIN_M * 1.5 and (abs(o.bot.lateral - side) < SIDE_M or abs(o.bot.lateral_goal - side) < SIDE_M):
                return True
        return False

    def _back_to_line(self, others):
        """Back to the line only when nobody is on it beside us; else it keeps its place until the lane is free (a yellow must not push a car into the one beside it)."""
        if not self._lane_busy(0.0, others) or abs(self.bot.lateral) < SIDE_M / 2:
            self.bot.lateral_goal = 0.0
        else:
            self.bot.lateral_goal = self.bot.lateral

    def decide_pass(self, others):
        """Moves over to the side when a clearly slower car is just ahead (never under a yellow, a VSC/FCY or in the pit lane) and back to the line once it is behind."""
        b = self.bot
        if b.path != "fast" or self.state.flag in ("yellow", "vsc", "fcy", "checkered"):
            self._passing = None
            if b.path == "fast":
                self._back_to_line(others)
            else:
                b.lateral_goal = 0.0
            return
        if self._passing is not None:
            o = self._passing
            gap = (o.bot.s - b.s + b.fast.total / 2) % b.fast.total - b.fast.total / 2   # (signed: + ahead, - behind)
            bend = max(abs(b.fast.curvature(b.s + d)) for d in (0.0, 20.0, 40.0)) > PASS_MAX_CURV * 2
            if o not in others or o.bot.path != "fast" or gap > PASS_M * 2 or (bend and gap > 0):   # (it went into the pits, left, pulled away, or a bend is coming before it got by: no pass was made)
                self._passing = None
                self._back_to_line(others)
            elif gap < -JOIN_M * 1.5:
                self._passing = None
                self.passes += 1
                self._back_to_line(others)
            return
        if abs(b.lateral) > SIDE_M / 2:   # still off the line from the last one: first back, then it looks again
            self._back_to_line(others)
            return
        if max(abs(b.fast.curvature(b.s + d)) for d in (0.0, 25.0, 50.0, 75.0)) > PASS_MAX_CURV:   # (a driver starts a pass on a straight or in a braking zone, not in the middle of a bend)
            return
        for o in sorted((o for o in others if o is not self and o.bot.path == "fast"), key=lambda o: (o.bot.s - b.s) % b.fast.total):   # nearest ahead first
            gap = (o.bot.s - b.s) % b.fast.total
            closing = max(0.0, (self.kmh - o.kmh) / 3.6)
            if 0 < gap < PASS_M + closing * 1.5 and self.kmh - o.kmh >= -1.0 and o.kmh < self.pace - PASS_DV and abs(o.bot.lateral - b.lateral) < SIDE_M:   # (the faster the closing, the sooner it must start moving over)
                side = PASS_SIDE if o.bot.lateral <= 0 else -PASS_SIDE   # (the opposite of where that car is; left by default)
                if self._lane_busy(side, others):
                    side = -side
                    if self._lane_busy(side, others):
                        return   # (no room on either side: it stays behind)
                b.lateral_goal, self._passing = side, o
            return   # (only the nearest car ahead is looked at)

    def step(self, dt: float, others=()):
        """One step; returns the lap time in ms when the line was crossed. The pit stop: after `pit_every` s of driving it comes in, waits `stop_s` s in its box and goes on."""
        b = self.bot
        if not b.in_pit:
            self.since_pit += dt
            self.want_pit = self.pit_every > 0 and self.since_pit >= self.pit_every
        elif b.parked and self.want_pit:
            self.stopped_for += dt
            if self.stopped_for >= self.stop_s:
                self.want_pit, self.since_pit, self.stopped_for = False, 0.0, 0.0
                self.pits += 1
        self.decide_pass(others)
        mode = "in" if self.want_pit else "lead"
        return b.step(dt, mode, max(0.1, self.target(others)))   # (never 0: PaceBot reads a 0 «in» as «go in at the pit speed», through the car in front)


def drive_field(drivers: list, racers: list[RaceBot], stop: threading.Event):
    """One loop for every bot of the process (each its own connection): they see each other, which is what the following needs."""
    t = time.monotonic()
    kins = [pb.kinematics.Kinematics() for _ in racers]
    while not stop.is_set():
        now = time.monotonic()
        dt, t = now - t, now
        for d, r, kin in zip(drivers, racers, kins):
            if d.new_sessions != getattr(d, "_seen", d.new_sessions):
                r.reset()
            d._seen = d.new_sessions
            lap = r.step(dt, racers)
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
    ap.add_argument("--bots", nargs="+", required=True, help="guid:name:pace_kmh")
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
            guid, name, kmh = spec.split(":")
            d = fc.FakeDriver(a.host, a.port, guid=int(guid), name=name, car=a.car, password=a.password).connect()
            drivers.append(d)   # (in the list at once: if the next one fails, `finally` closes this one)
            d.lights = True
            bot = pb.load_lines(a.content, d.track, d.track_config, a.lines)
            bot.grid(len(drivers) - 1)   # (each on its own grid place)
            racers.append(RaceBot(bot, float(kmh), a.pit_every, a.stop, state))
        drive_field(drivers, racers, stop)
    except KeyboardInterrupt:
        pass
    finally:
        state.stop.set()
        for d in drivers:
            d.disconnect()


if __name__ == "__main__":
    main()
