"""What happens in the field under a caution, NASCAR style: the order is frozen when the yellow comes out, nobody passes, the free pass (lucky dog) and the wave-around, and the order of the restart.

Plain state, no I/O: `RaceControl` makes one `Caution` when the flag goes from green to any caution (with the progress of every car from app/live/field.py) and drops it when the green comes out. It only
DECIDES (ids, never names or messages); the adapter (app/racecontrol.py) turns that into notices and drive-throughs. The rules are the CARS Tour rulebook's (2026-1-3A, 4.10-4.15), which are the
Cup's in the parts that matter here:
  * the order is the progress of every car at the moment of the caution (4.10.3.4); the leader is the first. Cars one lap or more behind the leader are LAPPED.
  * nobody passes: two cars close to each other (within CLOSE of a lap) that swap places for PASS_HOLD seconds, by more than PASS_MARGIN, make the car that is now in front a CANDIDATE. It becomes a violator
    -- once per caution -- only if, when it crosses the line next (at least GIVE_BACK_MIN s later), it is still in front: giving the place back, for GIVE_BACK_HOLD s, clears it.
    Not a violation: a car that was ahead in the frozen order getting its place back (a lapped car that the leader physically goes by, a place lost by going wide), a pass of a car that is (nearly)
    stopped or much slower than the passer (SLOW_RATIO), any pass by or of a car the caller exempts (pit lane, also when it was exempt at the START of the move; directed to pass), and the free pass / wave-around
    cars once they are directed (`allow`). When two or more cars pass the same car within CASCADE_S the manager does not punish by itself: it is left for the director to review (`reviews`).
  * the FREE PASS (4.13) goes to the first lapped car of the frozen order; if that one is not eligible (involved in the caution, was in the pits, under a penalty) there is NO free pass -- it does not go to the next one.
  * the WAVE-AROUND: the lapped cars (but the free pass one) that are physically between the leader and the pace car, which can pass the pace car and unlap themselves.
  * the PITS ARE CLOSED while it lasts (this league's rule, not the rulebook's): a car that enters the pit lane is a violator, unless it was already there when the yellow came out, it is involved in a contact
    (damaged), it has a drive-through to serve (the pit lane is how it is served) or the director let it in (`pit_allow`). One violation per car, on the tail of the restart like a passer.
    They open by themselves after the first full lap under the caution (`open_pits`, app/live/racecontrol.py `caution_lap`), and at once in a STAGE BREAK, so the cars can make their stops. A car that joins the server under the yellow starts in its box: never judged for it.
  * the RESTART ORDER (4.14.5): lead lap cars that did not pit, lead lap cars that pitted, lapped cars, the free pass car, involved cars and wave-around cars, penalty cars.
"""

from __future__ import annotations

from itertools import combinations

from app.live.field import ring

LAPPED_MIN_GAP = 0.9  # of a lap: the scoring counters only say "lapped" for a car at least this far behind the leader on the track
CLOSE = 0.05          # of a lap: two cars further apart than this are not compared
PASS_MARGIN = 0.005   # of a lap: how far in front a car has to be to count as having passed (on a 4 km track: 20 m)
PASS_HOLD = 5.0       # s the swapped order has to last: a car that passes and gives the place back within this time is not a violator
GIVE_BACK_MIN = 20.0  # s after a pass is confirmed before it is judged (the passed car may still report the pit lane; the passer may give the place back)
GIVE_BACK_MAX = 120.0 # s: a passer that does not cross the line in this time (stopped, slow) is judged anyway
GIVE_BACK_HOLD = 2.0  # s behind the passed car again that count as having given the place back
SLOW_KMH = 15.0       # the car that is passed is this slow or slower: it is stopped, passing it is not a violation
SLOW_RATIO = 0.6      # ...or this fraction of the passer's speed (a car that went wide and is crawling back: the field going by it is not a violation)
CASCADE_S = 15.0      # s: two or more cars passing the same car inside this time are for the director, not for the automatic judge (less than GIVE_BACK_MIN: a verdict never comes before the cascade is known)
SPIN_KMH = 15.0       # a car on the track slower than this while the field is moving has spun (or stopped): it goes to the back of the line
SPIN_HOLD = 2.0       # s it has to stay that slow (a brake for a car ahead is not a spin)
FIELD_MOVING_KMH = 40.0   # the pace car (or the fastest car, without one) is at least this fast: the field is rolling, so a stopped car is not just waiting behind a stopped pace car
FORM_GAP = 0.05      # of a lap: a car this close behind the pace car (and nearer to it than the leader) is lining up behind it before the leader has caught it
PACE_GAP = 0.03       # of a lap: where the pace car is in front of the leader when it is not known (the virtual one)


class Caution:
    def __init__(self, progress: dict[int, float], now: float, involved=(), penalised=(), pitted=(), pace_only: bool = False, completed_laps: dict[int, int] | None = None, keep_frozen: bool = False) -> None:
        self.keep_frozen = keep_frozen   # the order was handed in (the F1 reference of a red flag): the restart keeps it, it is not the order of the moment
        self.pace_only = pace_only   # a yellow without NASCAR (practice, qualifying) behind a pace car: only its lap count, the "to go" and the green; no free pass, no wave-around, no judging, pits open
        self.t0 = now
        self.p0 = dict(progress)
        self.completed_laps = dict(completed_laps) if completed_laps is not None else None
        self.frozen = sorted(self.p0, key=lambda c: -self.p0[c])
        self.leader = self.frozen[0] if self.frozen else None
        self.involved, self.pitted, self.penalised = set(involved), set(pitted), set(penalised)
        self.allowed: set[int] = set()    # cars directed to pass (free pass, wave-around): not violators
        self.violators: set[int] = set()
        self.free_crossed = False         # the free pass car has crossed the line under this caution: from then on it lines up at the very back
        self.spun: list[int] = []         # cars that spun or stopped on the track under the caution, in the order it happened: they restart at the very back, with or without contact
        self._stopped: dict[int, float] = {}   # car -> since when it has been (almost) stopped on the track
        self.pit_ok: set[int] = set(pitted) | set(involved)   # cars that may be in the pit lane: there already when the yellow came out, involved (damaged), or let in by the director
        self.pit_entered: set[int] = set()                    # cars that reported the pit lane without being in pit_ok, not judged yet
        self.pit_broken: set[int] = set()                     # cars already judged for it (once per caution)
        self.pits_open = pace_only                            # the stage break: the pit lane is open to everybody (that is what the break is for)
        self._pending: dict[tuple[int, int], dict] = {}   # (passer, the car it passed) -> {t0, lap, back}: judged at the passer's next crossing of the line (GIVE_BACK_MIN s later at least)
        self._pit_start: set[tuple[int, int]] = set()      # pairs whose move began with one of the two in the pit lane (a car leaving the pits is not judged, whatever the report says later)
        self._passed_by: dict[int, list[tuple[float, int]]] = {}   # passed car -> [(when, passer)] of the passes that were not exempt
        self.reviews: list[dict] = []     # {passed, passers}: for the director, nobody is punished by the automatic judge
        self.waved: list[int] = []        # the wave-around cars once the restart has been called ("to go")
        self.restart: list[int] = []      # the restart order once it has been called
        self._signs: dict[tuple[int, int], int] = {}
        self._since: dict[tuple[int, int], float] = {}
        self.gone: set[int] = set()       # cars that left the track list during the caution (disconnected): the slot may be somebody else's now, it is never judged again
        self.free_pass = None if pace_only or keep_frozen else self._pick_free_pass()   # (a red-flag restart keeps the order: no free pass)
        if self.free_pass is not None:
            self.allowed.add(self.free_pass)   # it has to make its way up to the pace car through the line
        self._seed(progress)

    # ---- the order ---------------------------------------------------------------------------------------------------------------------------------------------
    def lapped(self) -> list[int]:
        """Cars a lap or more behind the leader at the moment of the caution, in frozen order."""
        if self.leader is None:
            return []
        if self.completed_laps is not None:
            # A missing counter is unknown, not a zero and not a spline-based guess.
            # The leader of the scoring table may differ from the spline leader.
            top = max((self.completed_laps[c] for c in self.frozen if c in self.completed_laps), default=None)
            # ...but a counter one lap short is not enough: the leader may have crossed the line a moment before the pack right behind it (Talladega 2026-12-11: P2 was "lapped" and got the free pass over a car
            # three laps down). It has to be nearly a lap behind on the track as well.
            lead = self.p0[self.leader]
            return [c for c in self.frozen if top is not None and c in self.completed_laps and top - self.completed_laps[c] >= 1 and lead - self.p0[c] >= LAPPED_MIN_GAP]
        top = self.p0[self.leader]
        return [c for c in self.frozen if top - self.p0[c] >= 1.0]

    def _pick_free_pass(self) -> int | None:
        lapped = self.lapped()
        if not lapped:
            return None
        first = lapped[0]
        return None if first in self.involved or first in self.pitted or first in self.penalised else first

    def wave_around(self, progress: dict[int, float], pace_progress: float | None = None) -> list[int]:
        """Lapped cars (not the free pass one, not involved, not pitted) now between the leader and the pace car, nearest the pace car first."""
        if self.leader is None or self.leader not in progress:
            return []
        lead = progress[self.leader]
        gap = ring(pace_progress - lead) if pace_progress is not None else PACE_GAP
        out = []
        for c in self.lapped():
            if c == self.free_pass or c in self.involved or c in self.pitted or c not in progress:
                continue
            ahead = ring(progress[c] - lead)
            if 0 < ahead <= max(gap, PACE_GAP):
                out.append((ahead, c))
        return [c for _, c in sorted(out, reverse=True)]

    def restart_order(self, waved=(), pitted_exit=()) -> list[int]:
        """The restart order (see the module docstring). `pitted_exit` = the cars that pitted, in the order they left the pits (the rest of the pitted go by frozen order)."""
        waved, bad = set(waved), self.penalised | self.violators | set(self.spun)
        lapped = set(self.lapped())
        exit_rank = {c: i for i, c in enumerate(pitted_exit)}
        lead = [c for c in self.frozen if c not in lapped and c not in self.involved and c not in bad]
        stayed = [c for c in lead if c not in self.pitted]
        pitted = sorted((c for c in lead if c in self.pitted), key=lambda c: exit_rank.get(c, len(exit_rank)))
        down = [c for c in self.frozen if c in lapped and c != self.free_pass and c not in self.involved and c not in waved and c not in bad]
        free = [self.free_pass] if self.free_pass is not None and self.free_pass not in bad else []
        mess = [c for c in self.frozen if c in self.involved and c not in bad] + [c for c in self.frozen if c in waved and c not in self.involved and c not in bad]
        tail = [c for c in self.frozen if c in bad and c not in self.spun] + [c for c in self.spun if c in self.frozen]   # (the spun ones last, in the order they spun)
        seen: set[int] = set()
        return [c for c in stayed + pitted + down + free + mess + tail if not (c in seen or seen.add(c))]

    def check_spins(self, speeds: dict[int, float], pace_kmh: float | None, exempt, progress: dict[int, float], now: float) -> list[int]:
        """Cars that have just spun or stopped on the track while the field rolls (SPIN_KMH for SPIN_HOLD s): they go to the very back, whether or not they touched anybody. Not the cars in the pit lane (reports in
        `exempt`, or in the pits when the yellow came out / let in), not a car that joined after the yellow, not while the pace car is stopped (the field waits behind it)."""
        if pace_kmh is None or pace_kmh < FIELD_MOVING_KMH:
            self._stopped.clear()
            return []
        out = []
        skip = set(exempt) | self.pitted | self.pit_ok | self.pit_entered | self.pit_broken | self.gone | set(self.spun)
        for c, v in speeds.items():
            if c in skip or c not in progress or c not in self.p0:
                self._stopped.pop(c, None)
            elif v >= SPIN_KMH:
                self._stopped.pop(c, None)
            elif now - self._stopped.setdefault(c, now) >= SPIN_HOLD:
                self.spun.append(c)
                out.append(c)
                if c in self.restart:   # (the "to go" was called already: the restart line moves him to the back too, so the car that leads is the right one)
                    self.restart.remove(c)
                    self.restart.append(c)
        return out

    def line_up(self, in_pits=(), exits=()) -> list[int]:
        """The line the field forms behind the pace car as it stands now: every car where it was when the yellow came out, the lapped ones too (between the same cars), with the cars that lose the place at
        the back: the ones in the pit lane at this moment, the penalised and the violators, the free pass car once it has crossed the line (`free_crossed`) and, last of all, the cars that spun or stopped on the
        track (in the order it happened), with or without contact. The car behind one that leaves simply moves up behind the one that is now ahead of it. `exits`: the cars that pitted in the order they left the pit lane:
        the pit group lines up in that order, whoever is out first goes first (2026-11-30, owner); a car not in it goes by the frozen order after them."""
        pits, bad = set(in_pits) | self.pitted, self.penalised | self.violators   # (a car that pitted keeps losing the place after it leaves the pit lane: `pitted` is what the restart order uses too)
        free = [self.free_pass] if self.free_crossed and self.free_pass is not None else []
        back = pits | bad | set(free) | set(self.spun)
        line = [c for c in self.frozen if c not in back and c not in self.gone]
        back_of = lambda c: c not in self.gone   # (a car that left: its slot may be somebody else's now, it is in no group)
        rank = {c: i for i, c in enumerate(exits)}
        pit_group = sorted(self.frozen, key=lambda c: rank.get(c, len(rank)))   # (stable: the frozen order among the cars with no exit known)
        return line + [c for c in pit_group if c in pits and c not in bad and c not in free and c not in self.spun and back_of(c)] + [c for c in self.frozen if c in bad and c not in free and c not in self.spun and back_of(c)] \
            + [c for c in free if c not in self.spun and back_of(c)] + [c for c in self.spun if c in self.frozen and back_of(c)]

    def early_formers(self, progress: dict[int, float], pace_progress: float | None, order: list[int]) -> dict[int, int]:
        """Lead-lap cars lining up behind the pace car BEFORE the leader has reached it (the field forms behind the leader, who is the one that meets the pace car first): {car: the car it has to line up behind}.
        Only a notice, nobody is punished. Lapped, involved, penalised, the free pass and the leader itself are never early; nothing when the leader is already ahead of the pace car."""
        if pace_progress is None:
            return {}
        lapped, bad = set(self.lapped()), self.penalised | self.violators | set(self.spun)
        lead = [c for c in order if c in progress and c not in lapped and c not in self.involved and c not in bad and c != self.free_pass and c not in self.gone]
        if len(lead) < 2:
            return {}
        behind_pace = lambda c: ring(pace_progress - progress[c])   # how far behind the pace car the car is (negative: ahead of it)
        d_lead = behind_pace(lead[0])
        if d_lead <= 0:
            return {}
        return {c: order[order.index(c) - 1] for c in lead[1:] if 0 < behind_pace(c) < min(d_lead, FORM_GAP)}

    def call_restart(self, progress: dict[int, float], pace_progress: float | None = None, exits=(), line: list[int] | None = None) -> tuple[list[int], list[int], set[int]]:
        """'To go': the wave-around cars may pass (they are not violators any more) and the restart order is fixed. -> (order, waved, cars that may choose their lane). `exits`: the cars that pitted, in
        the order they left the pit lane. `line`: the line announced to the drivers (`line_up`) of a RACE without NASCAR: its restart is that line, never the order of the moment (2026-11-30: the notices
        said one order and the field restarted in another)."""
        if self.pace_only and not self.keep_frozen and line is not None:
            now_order = sorted(progress, key=lambda c: -progress[c])
            self.waved, self.restart = [], [c for c in line if c in progress] + [c for c in now_order if c not in line]   # (a car that joined after the yellow: behind, as it runs)
            return self.restart, [], set()
        if self.pace_only or self.keep_frozen:   # (nobody was frozen: the restart is the order of the moment; or the order was handed in by a red flag: it stays, no wave-around either)
            now_order = sorted(progress, key=lambda c: -progress[c])
            self.waved, self.restart = [], ([c for c in self.frozen if c in progress] + [c for c in now_order if c not in self.frozen] if self.keep_frozen else now_order)
            return self.restart, [], set()
        self.waved = self.wave_around(progress, pace_progress)
        self.allowed.update(self.waved)
        self.restart = self.restart_order(self.waved, exits)
        bad = self.penalised | self.violators | set(self.spun)
        choosers = {c for c in self.restart if c not in self.involved and c not in bad and c not in self.waved and c != self.free_pass}
        return self.restart, self.waved, choosers

    def snapshot(self) -> dict:
        return {"leader": self.leader, "free_pass": self.free_pass, "order": self.frozen, "lapped": self.lapped(), "involved": sorted(self.involved), "violators": sorted(self.violators),
                "waved": self.waved, "restart": self.restart, "pit_ok": sorted(self.pit_ok), "pit_broken": sorted(self.pit_broken), "reviews": list(self.reviews)}

    # ---- nobody passes -----------------------------------------------------------------------------------------------------------------------------------------
    def _seed(self, progress: dict[int, float]) -> None:
        for a, b in combinations(sorted(self.p0), 2):
            s = ring(progress[a] - progress[b])
            if abs(s) <= CLOSE:
                self._signs[(a, b)] = 1 if s > 0 else -1

    def allow(self, *cars: int) -> None:
        self.allowed.update(cars)

    def remove(self, car: int) -> None:
        """A car that is not a competitor (it was named the pace car during the caution): out of the order, the lapped list and every set. Its free pass is not given to the next one."""
        self.p0.pop(car, None)
        if self.completed_laps is not None:
            self.completed_laps.pop(car, None)
        self.frozen = [c for c in self.frozen if c != car]
        for group in (self.involved, self.pitted, self.penalised, self.allowed, self.violators):
            group.discard(car)
        self._pending = {k: t for k, t in self._pending.items() if car not in k}
        self._forget(car)
        self.pit_ok.discard(car); self.pit_entered.discard(car); self.pit_broken.discard(car)
        self.waved, self.restart = [c for c in self.waved if c != car], [c for c in self.restart if c != car]
        if self.free_pass == car:
            self.free_pass = None
        if self.leader == car:
            self.leader = self.frozen[0] if self.frozen else None

    def _forget(self, car: int) -> None:
        """A car that is not in the judgement any more (named the pace car, or it left the server): nothing it did or suffered stays in the passes under watch or in the reviews."""
        self._pit_start = {k for k in self._pit_start if car not in k}
        self._passed_by.pop(car, None)
        for passed, seen in list(self._passed_by.items()):
            self._passed_by[passed] = [(when, c) for when, c in seen if c != car]
        self.reviews = [r for r in ({**r, "passers": [c for c in r["passers"] if c != car]} for r in self.reviews if r["passed"] != car) if len(r["passers"]) >= 2]

    def pit_enter(self, car: int) -> None:
        """The car's hub says it is in the pit lane. Not judged: a car that joined after the yellow (it appears in its box: it is not in `p0`), nor anybody while the pits are open."""
        if car in self.p0 and not self.pits_open and car not in self.pit_ok and car not in self.pit_broken:
            self.pit_entered.add(car)

    def open_pits(self) -> None:
        self.pits_open = True   # (an entry reported before is still judged: the pits were closed when it happened)

    def pit_allow(self, car: int, allowed: bool) -> None:
        """The director lets a car into the pit lane (or takes the permission back; a car already judged stays judged)."""
        if allowed:
            self.pit_ok.add(car)
            self.pit_entered.discard(car)
        else:
            self.pit_ok.discard(car)

    def pit_breakers(self, serving=()) -> list[int]:
        """The cars that entered the closed pit lane since the last look (once each). `serving` = cars with a drive-through listed: the pit lane is how they serve it."""
        out = [c for c in sorted(self.pit_entered) if c not in serving and c not in self.gone]
        self.pit_entered.clear()
        self.pit_broken.update(out)
        self.violators.update(out)
        return out

    def void_free_pass(self) -> int | None:
        """The free pass car went to the pits: no free pass (and no permission to pass). Returns that car."""
        car, self.free_pass = self.free_pass, None
        self.allowed.discard(car)
        return car

    def check(self, progress: dict[int, float], speeds: dict[int, float], now: float, exempt=()) -> list[int]:
        """The cars that became violators now (once each). `speeds` in km/h; `exempt` = cars in the pit lane or otherwise not judged."""
        out: list[int] = []
        newly = {c for c in self.p0 if c not in progress} - self.gone
        self.gone.update(newly)
        for c in newly:
            self._forget(c)
        known = sorted(c for c in progress if c in self.p0 and c not in self.gone)
        for key in [k for k in self._signs if k[0] in self.gone or k[1] in self.gone]:
            self._signs.pop(key)
            self._since.pop(key, None)
            self._pit_start.discard(key)
        rank = {c: i for i, c in enumerate(self.frozen)}
        for a, b in combinations(known, 2):
            s = ring(progress[a] - progress[b])
            key = (a, b)
            if abs(s) > CLOSE:
                self._signs.pop(key, None)
                self._since.pop(key, None)
                self._pit_start.discard(key)
                continue
            sign = 1 if s > 0 else -1
            old = self._signs.get(key)
            if old is None:
                self._signs[key] = sign
            elif sign == old or abs(s) < PASS_MARGIN:
                self._since.pop(key, None)
                self._pit_start.discard(key)
            else:
                start = self._since.setdefault(key, now)
                if a in exempt or b in exempt:
                    self._pit_start.add(key)
                if now - start < PASS_HOLD:
                    continue
                self._since.pop(key, None)
                self._signs[key] = sign
                pit_start = key in self._pit_start
                self._pit_start.discard(key)
                passer, passed = (a, b) if s > 0 else (b, a)
                if passer in self.violators or (passer, passed) in self._pending or passer in self.allowed or passer in exempt or passed in exempt or pit_start:
                    continue
                if rank.get(passer, 0) < rank.get(passed, 0):
                    continue   # (it was ahead in the frozen order: getting the place back, or a lapped car the leader goes by, is not a pass)
                if passed in self.involved:
                    continue   # (the car of the incident that brought the yellow out: the field goes by it while it gets going again, and it restarts behind anyway)
                if speeds.get(passed, 0.0) <= max(SLOW_KMH, SLOW_RATIO * speeds.get(passer, 0.0)):   # (stopped, much slower, or its speed is not known: not judged)
                    continue
                seen = [(when, c) for when, c in self._passed_by.get(passed, []) if now - when <= GIVE_BACK_MAX + CASCADE_S]   # (older ones can no longer be near a pass that is still waiting)
                self._passed_by[passed] = seen + [(now, passer)]
                self._pending[passer, passed] = {"t0": now, "lap": int(progress[passer] // 1), "back": None}
        for (passer, passed), p in list(self._pending.items()):
            if passer in self.violators or passer in self.gone or passed in self.gone or passer in self.allowed or passer in exempt or passed in exempt:
                del self._pending[passer, passed]   # (the passed car reached the pit lane, or one of them left, or the passer was directed to pass: nobody is judged)
                continue
            s = ring(progress[passer] - progress[passed])
            if s < -PASS_MARGIN:   # behind again: has it stayed there?
                p["back"] = now if p["back"] is None else p["back"]
                if now - p["back"] >= GIVE_BACK_HOLD:
                    del self._pending[passer, passed]   # (the place was given back)
                    continue
            else:
                p["back"] = None
            age, lap = now - p["t0"], progress[passer] // 1
            crossed = lap > p["lap"] and age >= GIVE_BACK_MIN   # (a crossing at least GIVE_BACK_MIN s after the pass: the end of the lap the passer had to give the place back in)
            p["lap"] = max(p["lap"], lap)
            if not (crossed or age >= GIVE_BACK_MAX):
                continue
            del self._pending[passer, passed]
            if s <= PASS_MARGIN:   # (no longer clearly in front: the benefit of the doubt)
                continue
            by = {c for when, c in self._passed_by.get(passed, []) if abs(when - p["t0"]) <= CASCADE_S}   # (the passes near this one in time, not near the verdict)
            if len(by) >= 2:   # several cars went by the same one (it went wide, it was slow): not for the automatic judge
                if not any(r["passed"] == passed and set(r["passers"]) >= by for r in self.reviews):   # (a later cascade on the same car is another review; one that grows an earlier one replaces it)
                    self.reviews = [r for r in self.reviews if not (r["passed"] == passed and set(r["passers"]) <= by)][-19:] + [{"passed": passed, "passers": sorted(by)}]
                continue
            self.violators.add(passer)
            out.append(passer)
        return out
