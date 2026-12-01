"""Gearing seen on the wire: each car's speed per 1000 rpm in each gear, from the acServer's CAR_UPDATE (about 5 a second), against the other cars of the same model.

With a fixed setup every car of a model has the same gear ratios and final drive, so in each gear the same speed/rpm. A car whose ratio is off has another gearing (or tyre radius) than the
rest: evidence for /admin/setup (app/setupcheck.py), never a verdict. The numbers are the CLIENT's own (the acServer relays what each game sends through AC's netcode), but on a channel apart
from our CSP script: a car whose signed setup says «the fixed one» while its gearing is not is lying on one of the two.

What it sees: gear ratios, final drive, wheel radius. What it does NOT: more power, less mass, more grip or downforce (none changes speed/rpm), or a client that also fakes the rpm it sends.
Noise kept out: R, N and 1st (launch wheelspin), the packets around a gear change (the gear and the rpm of one packet may belong to different moments), braking and sudden speed jumps
(not the limiter: there speed and rpm stand still together, the ratio is still the gearing's; the median takes its bounces); horizontal speed only (no slopes); samples older than MAX_AGE. ponytail: thresholds are first guesses (no real session measured yet); tune TOL / SUSPECT with the first races.
"""
import math
import statistics
import threading
import time
from collections import deque

from app import anticheat_log

MIN_GEAR = 3            # raw ACSP gear: 0 = R, 1 = N, 2 = 1st; from 2nd up
MAX_GEAR = 10
MIN_RPM, MIN_SPEED = 2500, 8.0   # rpm, m/s
SETTLE = 2              # packets skipped after a gear change
MIN_SAMPLES = 25        # clean samples of one gear before it is compared
MAX_SPREAD = 0.015      # a car's own samples must agree within this (median absolute deviation / median), and so must the reference cars among themselves
TOL, SUSPECT = 0.03, 0.015   # off by more than TOL in a gear, or by more than SUSPECT the same way in SUSPECT_GEARS gears (the signature of a final drive) = odd
SUSPECT_GEARS = 3
MAX_AGE = 600.0         # s a sample is kept
WINDOW = 60


class Gearing:
    """One per ACSP client. observe() runs on the event loop at every CAR_UPDATE; verdicts() runs in a request thread: both under the lock, which guards nothing slow."""

    def __init__(self, server_id=None) -> None:
        self.server_id = server_id
        self._logged = {}
        self._lock = threading.Lock()
        self._owner: dict[int, str] = {}                    # car slot -> the Steam ID its samples belong to
        self._samples: dict[tuple[int, int], deque] = {}   # (slot, raw gear) -> (time, speed per 1000 rpm)
        self._last: dict[int, tuple[int, float, int]] = {}  # slot -> (last raw gear, last speed, packets since the gear changed)

    def drop(self, car_id: int) -> None:
        with self._lock:
            self._forget(car_id)

    def _forget(self, car_id: int) -> None:
        self._owner.pop(car_id, None)
        self._last.pop(car_id, None)
        for k in [k for k in self._samples if k[0] == car_id]:
            del self._samples[k]

    def observe(self, car_id: int, guid: str | None, gear: int, rpm: int, velocity, now: float | None = None) -> None:
        if not guid or not 0 <= car_id <= 255:
            return
        try:
            speed = math.hypot(float(velocity[0]), float(velocity[2]))
            gear, rpm = int(gear), int(rpm)
        except (TypeError, ValueError, IndexError):
            return
        if not math.isfinite(speed):
            return
        now = time.time() if now is None else now
        with self._lock:
            if self._owner.get(car_id) != guid:   # (a new driver in the slot: the old one's samples are not theirs)
                self._forget(car_id)
                self._owner[car_id] = guid
            prev = self._last.get(car_id)
            since = 0 if prev is None or prev[0] != gear else prev[2] + 1
            self._last[car_id] = (gear, speed, since)
            if not MIN_GEAR <= gear <= MAX_GEAR or rpm < MIN_RPM or speed < MIN_SPEED or since < SETTLE:
                return
            dv = speed - prev[1] if prev else 0.0
            if dv < -0.3 or dv > 2.0:   # (braking, or a jump: wheelspin / a lost packet)
                return
            q = self._samples.setdefault((car_id, gear), deque(maxlen=WINDOW))
            q.append((now, speed * 1000.0 / rpm))

    @staticmethod
    def _medians(samples: dict, now: float) -> dict[tuple[int, int], tuple[float, int]]:
        """(slot, gear) -> (median ratio, samples) of the gears that have enough fresh, consistent samples (from a copy: computed outside the lock)."""
        out = {}
        for key, q in samples.items():
            vals = [r for t, r in q if now - t <= MAX_AGE]
            if len(vals) < MIN_SAMPLES:
                continue
            m = statistics.median(vals)
            if m > 0 and statistics.median(abs(v - m) for v in vals) / m <= MAX_SPREAD:
                out[key] = (m, len(vals))
        return out

    def verdicts(self, cars: dict[int, dict], now: float | None = None) -> dict[int, dict]:
        """slot -> {guid, status learning|ok|odd, gears[{gear, dev_pct, n}], compared_with} for every slot of `cars` ({slot: {driver_guid, car_model, setup}}) whose samples are that driver's.
        A car is compared only with cars of the same model AND the same `setup` (its fixed setup name, None = free): two cars on another setup cannot make a right one look odd.
        `gear` in the answer is the driver's numbering (1 = first)."""
        now = time.time() if now is None else now
        with self._lock:   # (only a copy under the lock: the event loop's observe() waits for nothing slow)
            samples = {k: list(q) for k, q in self._samples.items()}
            owners = dict(self._owner)
        med = self._medians(samples, now)
        model = {s: ((c or {}).get("car_model"), (c or {}).get("setup")) for s, c in cars.items()}
        out = {}
        for slot, car in cars.items():
            guid = (car or {}).get("driver_guid")
            if not guid or owners.get(slot) != guid:
                continue
            gears, peers_used = [], set()
            for (s, g), (m, n) in med.items():
                if s != slot:
                    continue
                refs = {o: med[(o, g)][0] for o in cars if o != slot and model[o] == model[slot] and model[slot][0] and (o, g) in med and owners.get(o) == (cars[o] or {}).get("driver_guid")}
                if len(refs) < 2:
                    continue
                vals = list(refs.values())
                ref = statistics.median(vals)
                if (max(vals) - min(vals)) / ref > MAX_SPREAD:   # (the others disagree among themselves: no reference)
                    continue
                peers_used |= set(refs)
                gears.append({"gear": g - 1, "dev_pct": round((m / ref - 1) * 100, 2), "n": n})
            gears.sort(key=lambda x: x["gear"])
            big = any(abs(x["dev_pct"]) > TOL * 100 for x in gears)
            same_way = max(sum(1 for x in gears if x["dev_pct"] > SUSPECT * 100), sum(1 for x in gears if x["dev_pct"] < -SUSPECT * 100))
            if big or same_way >= SUSPECT_GEARS:
                status = "odd"
            elif len(gears) >= 2:
                status = "ok"
            else:
                status = "learning"
            out[slot] = {"guid": guid, "status": status, "gears": gears, "compared_with": len(peers_used)}
            with self._lock:
                should_log = now - self._logged.get(guid, float("-inf")) >= 60
                if should_log:
                    self._logged[guid] = now
            if should_log:
                anticheat_log.log(self.server_id, "gear", guid, {"car": model[slot][0], "status": status, "gears": gears, "ratios": {str(g - 1): m for (s, g), (m, n) in med.items() if s == slot}})
        return out
