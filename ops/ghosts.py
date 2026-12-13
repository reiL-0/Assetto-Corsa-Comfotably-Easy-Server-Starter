"""The other cars as a driver sees them: every car the server relays (a human, the pace car, a bot of another process) as something `RaceBot` can follow, pass or queue behind.
A `Ghost` is a PaceBot stood where the car was seen (its place along the track's lines, how far beside the line, how fast) - no movement of its own."""
import math

try:
    from . import pace_bot as pb
except ImportError:   # (run as a script, ops/ on the path)
    import pace_bot as pb

LANE_M = 8.0   # a car this close to the pit lane line (and nearer to it than to the track's) is in the pit lane
STALE_S = 1.5  # a car not heard from for this long is gone (or its link is: the others stop drawing it too)


class Ghost:
    def __init__(self, fast, pit):
        self.bot = pb.PaceBot(fast, pit)
        self._seen = None   # (monotonic, x, z) of the last sample: the speed comes from the distance between two
        self.last = 0.0
        self._passing = None

    @property
    def kmh(self) -> float:
        return self.bot.top

    def see(self, t: float, x: float, y: float, z: float) -> None:
        b = self.bot
        if self._seen and t > self._seen[0]:
            v = math.hypot(x - self._seen[1], z - self._seen[2]) / (t - self._seen[0]) * 3.6
            b.top = v if self.last == 0.0 else 0.6 * b.top + 0.4 * v   # (a little smoothed: the server relays ~18 times a second)
        self._seen, self.last = (t, x, z), t
        sf, sp = b.fast.nearest((x, y, z)), b.pit.nearest((x, y, z))
        df = math.dist(b.fast.at(sf)[:3], (x, y, z))
        dp = math.dist(b.pit.at(sp)[:3], (x, y, z))
        in_pit = dp + 1.0 < df and dp < LANE_M   # (where the pit lane's line runs along the racing line - its entry and exit - the car counts as on the track, as RaceBot does for its own pit cars)
        b.path, b.s = ("pit", sp) if in_pit else ("fast", sf)
        line = b.pit if in_pit else b.fast
        lx, _, lz, yaw = line.at(b.s)
        b.lateral = b.lateral_goal = 0.0 if in_pit else -((x - lx) * math.cos(yaw) - (z - lz) * math.sin(yaw))   # (the inverse of PaceBot._raw: x = lx - lat*cos(yaw), z = lz + lat*sin(yaw))
        b.parked = b.top < 1.0


def update(ghosts: dict, drivers: list, fast, pit, now: float) -> list:
    """Refresh `ghosts` from what the drivers hear and return the live ones: every car that is not one of the drivers' own."""
    own = {d.session_id for d in drivers}
    for d in drivers[:1]:   # (the server relays every car to each client: one is enough)
        for cid, (t, x, y, z) in list(d.others.items()):
            if cid in own:
                continue
            ghosts.setdefault(cid, Ghost(fast, pit)).see(t, x, y, z)
    for cid in [c for c, g in ghosts.items() if now - g.last > STALE_S]:
        del ghosts[cid]
    return list(ghosts.values())
