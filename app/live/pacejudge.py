"""The delta by speed of a VSC / FCY: who gains time on a virtual car at the pace (the fixed-pace judge was removed: every flag is judged by delta).

Plain state, no I/O: `RaceControl.pace_tick` feeds it the field samples (app/live/field.py: their `stamp` is when the car's packet arrived, so the same packet is never counted twice), the speeds (km/h)
and the cars that said they are in the pit lane. A car's count restarts when its progress was re-anchored (epoch), when its slot changed hands (generation), when the samples have a hole (MAX_GAP_S)
or are stale, and in the pit lane. One verdict per (flag, car, slot generation): taking the penalty back by hand does not arm it again. Decisions are only returned (and logged, bounded): applying
a penalty is the caller's.
"""

from __future__ import annotations

import math
from collections import deque

from app.live.field import Sample
from app.live.sectors import GAIN_MARGIN_S, N

SUSTAINED_S = 1.5     # s of fresh samples over the limit that make a breach (first guess: to calibrate with real races)
MAX_GAP_S = 0.8       # a hole between two samples of a car (packets lost, a lag spike) restarts its count
FRESH_S = 1.5         # a sample older than this does not count
STANDING_KMH = 5.0    # a car that does not move is not "over" anything
LOG_MAX = 100


class PaceDeltaJudge:
    """The delta of a car with no reference lap of its own (an FCY always, a VSC until its model has a clean lap) against a VIRTUAL CAR that holds the pace from the moment the judging started:
    delta = the time this car has taken - the distance it has covered / pace. Positive = slower than the virtual car (right), negative = faster. It is worked out from the car's own speed, so it needs no
    sector, no spline and no length of the track. The tolerance in km/h is a dead band: from the pace up to pace + band the delta stands still (the virtual car matches the car), below the pace it climbs, above
    the band it falls as if the car were `band` km/h slower. The credit that can be banked is limited (`credit_s`, the same rule as app/live/sectors.py `DeltaJudge`: min(credit, delta + ...)); a car whose
    limited delta is judged at every sector line (the lap cut in N, as `DeltaJudge`): a sector that ends under -`tol_s` AND gaining (the delta fell more than GAIN_MARGIN_S over it) is a strike, any other clears
    them; `need` in a row are a breach, once per (flag, car, slot generation). When the grace ends only a debt is forgiven (delta = max(0, delta)): the credit the driver sees banked stays his (2026-11-30, owner).
    Same inputs and same holes as `PaceJudge`; plain state, no I/O."""

    def __init__(self, tol_s: float = 0.2, credit_s: float = 3.0, strikes: int = 2) -> None:
        self.tol_s, self.credit_s, self.need = tol_s, credit_s, strikes
        self._car: dict[int, dict] = {}   # car -> {epoch, generation, t: stamp of the last sample, delta}
        self._judged: set[tuple[int, int, int]] = set()
        self._flag = 0
        self.log: deque[dict] = deque(maxlen=LOG_MAX)

    def reset(self) -> None:
        self._car.clear(); self._judged.clear(); self.log.clear(); self._flag = 0

    def state(self, car: int) -> dict | None:
        c = self._car.get(car)
        return None if c is None else {"delta": round(c["delta"], 2), "strikes": c["strikes"]}

    def totals(self, flag_id: int) -> dict[int, tuple[int, float]]:
        """car -> (slot generation, the delta of the whole flag without the credit limit) of the cars being judged now in flag `flag_id`: what the car has gained (negative) or lost over the virtual car since the
        judging started. Empty when the judge has not looked at that flag yet (a flag that ended before the first look must not inherit what the one before left)."""
        return {} if flag_id != self._flag else {car: (c["generation"], c["real"]) for car, c in self._car.items()}

    def step(self, now: float, flag_id: int, active: bool, pace: float, band: float, samples: dict[int, Sample], speeds: dict[int, float], in_pit: set[int], punish_from: float = float("-inf"), need: int | None = None) -> list[dict]:
        """`active`: a VSC/FCY being run (the delta runs from the deployment, so a screen can show it). `punish_from`: the instant (clock of the samples' stamp) the grace ends: nothing is judged, and `real` does not count, before it; a car is only in breach while it is still GAINING on the virtual car (above pace + band), a debt carried at the legal speed is not an offence. `pace` and `band`: the pace and the tolerance, km/h. `need`: strikes in a row that make a breach (default 2). -> the NEW breaches [{car, generation, speed_kmh, delta_s, strikes}]."""
        need = need or self.need
        if not active or not pace or pace <= 0:
            self._car.clear()
            return []
        if flag_id != self._flag:
            self._flag = flag_id
            self._judged.clear(); self._car.clear()
        out = []
        for car in [c for c in self._car if c not in samples]:
            del self._car[car]
        for car, s in samples.items():
            v = speeds.get(car)
            if v is None or v != v or car in in_pit or now - s.stamp > FRESH_S:   # no news, garbage, the pit lane or stale: nothing of before carries over
                self._car.pop(car, None)
                continue
            st = self._car.get(car)
            if st is None or st["epoch"] != s.epoch or st["generation"] != s.generation or s.stamp - st["t"] > MAX_GAP_S:
                self._car[car] = {"epoch": s.epoch, "generation": s.generation, "t": s.stamp, "delta": 0.0, "real": 0.0, "p": s.progress, "mark": None, "strikes": 0}   # the virtual car starts level with this one
                continue
            if s.stamp <= st["t"]:
                continue   # the same packet again
            eff = v if v <= pace else pace if v <= pace + band else v - band   # (the dead band: pace .. pace + band counts as the pace)
            step_s = (s.stamp - st["t"]) * (1.0 - eff / pace)
            after = (s.stamp - max(st["t"], punish_from)) / (s.stamp - st["t"])   # the share of this interval that lies after the grace's end: 0 = all inside it, 1 = all after
            if st["t"] < punish_from <= s.stamp:   # the grace ends inside this interval: a debt run up during it is forgiven, the credit banked stays (what the screen shows is what is judged)
                st["delta"] = min(self.credit_s, max(0.0, st["delta"] + step_s * (1.0 - after)) + step_s * after)
            else:
                st["delta"] = min(self.credit_s, st["delta"] + step_s)
            if after > 0:
                st["real"] += step_s * after   # (no credit limit: what the car has gained or lost since the grace ended)
            st["t"] = s.stamp
            if not s.progress >= st["p"]:   # going backwards (or garbage): the stretch of sectors is broken, as on the hub
                st["mark"], st["strikes"] = None, 0
            crossed = s.progress == s.progress and st["p"] == st["p"] and math.floor(s.progress * N) > math.floor(st["p"] * N)
            st["p"] = s.progress
            if not crossed:
                continue
            mark, st["mark"] = st["mark"], st["delta"]   # (judged at the sector line: the delta against the one at the line before)
            if mark is None:
                continue
            gain = st["delta"] < mark - GAIN_MARGIN_S   # (still taking time off the virtual car: a debt held at the legal pace is not a new offence)
            st["strikes"] = st["strikes"] + 1 if after >= 1.0 and gain and st["delta"] < -self.tol_s else 0
            key = (flag_id, car, s.generation)
            if st["strikes"] >= need and key not in self._judged:
                self._judged.add(key)
                d = {"car": car, "generation": s.generation, "speed_kmh": round(v), "delta_s": round(st["delta"], 2), "strikes": st["strikes"]}
                out.append(d)
                self.log.append({"t": now, "flag": flag_id, **d, "limit": round(pace + band)})
        return out
