"""A monitor of the pace car in real races: every 2 s it leads a caution, one line {t, cmd, kmh, lat_g, flag} goes to `pace_log.jsonl` of the server (the pace the manager asked for, the speed the car really had,
and the PEAK sideways acceleration of those 2 s in g, from how fast its heading turned). Nothing acts on it: it is the data to tune the corner speed (ops/pace_bot.py PC_A_LAT) with real drivers behind it."""
import json
import math
from pathlib import Path

EVERY_S = 2.0
MIN_DT = 0.3        # s between the two samples a turn rate is read from (closer ones are noise)
MAX_BYTES = 2 << 20  # one backup (.1) is kept: at most ~4 MB per server


class PaceLog:
    def __init__(self, path: Path):
        self.path = path
        self._last = None   # (time, heading, m/s) of the last sample
        self._peak, self._since = 0.0, None

    def tick(self, now: float, cmd_kmh, vel, flag: str = "yellow") -> dict | None:
        """`vel` = (vx, vz) m/s of the pace car. -> the line that was written, or None."""
        speed = math.hypot(vel[0], vel[1])
        heading = math.atan2(vel[0], vel[1])
        if self._since is None:
            self._since = now
        if self._last and now - self._last[0] >= MIN_DT and speed > 1.0:
            d = (heading - self._last[1] + math.pi) % (2 * math.pi) - math.pi
            self._peak = max(self._peak, abs(d) / (now - self._last[0]) * (speed + self._last[2]) / 2 / 9.81)
            self._last = (now, heading, speed)
        elif not self._last:
            self._last = (now, heading, speed)
        if now - self._since < EVERY_S:
            return None
        line = {"t": round(now, 1), "cmd": cmd_kmh, "kmh": round(speed * 3.6), "lat_g": round(self._peak, 2), "flag": flag}
        self._peak, self._since = 0.0, now
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size > MAX_BYTES:
                self.path.replace(self.path.with_name(self.path.name + ".1"))
            with self.path.open("a") as f:
                f.write(json.dumps(line) + "\n")
        except OSError:
            return None   # (a monitor never gets in the way)
        return line

    def idle(self) -> None:
        """The pace car is not leading: the next lap of leading starts its window afresh."""
        self._last = self._since = None
        self._peak = 0.0
