"""Live timing state built from ACSP events: who is on track, their laps, and where they are."""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field

NS = 1_000_000  # ACSM reports lap times in nanoseconds; ACSP gives milliseconds
NO_TIME = 999_999_999  # acServer's smallest "no lap yet" sentinel (also 0xFFFFFFFF)
RACE = 3  # ACSP / ACSM session type
COLLISION_WITH_CAR = 10  # (acsp.py's client_event types)
EVENTS_MAX = 30          # the live page's session feed: the newest events only
CONTACT_KEEP_S = 600     # a contact stays on the live map for 10 min
CONTACTS_MAX = 200       # (a pile-up in a full field fits; older ones than 10 min go anyway)
MARKS = 100              # race gaps: the lap cut in 100 points; each car remembers when it passed each of them
STOP_KMH = 5.0           # slower than this on track = "stopped"


@dataclass
class Driver:
    car_id: int
    name: str = ""
    guid: str = ""
    model: str = ""
    skin: str = ""
    connected: bool = True
    best_ms: int = 0
    last_ms: int = 0
    laps: int = 0
    total_ms: int = 0
    top_kmh: float = 0.0
    valid_laps: int | None = None  # laps without cuts (None: this board does not know, as when it is read from the log); the best of them is `best_valid_ms` (0 = none)
    best_valid_ms: int = 0
    kept_ms: int = 0  # best lap brought from the practice kept across an idle stop (app/practicekeep.py): the server's own table starts empty and must not lower it
    best_splits: list[int] = field(default_factory=list)  # [s1_ms, s2_ms, s3_ms] for best_ms
    last_splits: list[int] | None = None  # the sectors of the lap just completed (None: none worked out for it): the track record keeps the ones of ITS lap, not of the session's best
    best_sectors: list[int] = field(default_factory=list)  # [s1, s2, s3]: the quickest of each sector over the valid laps (not all from one lap); their sum is the potential lap
    pos: tuple[float, float, float] = (0.0, 0.0, 0.0)
    pos_at: float | None = None   # epoch s when `pos` came in (CAR_UPDATE): the live map times each position by it, not by when the board was read
    spline: float = 0.0
    last_cuts: int = 0      # cuts of the last completed lap (the live page strikes it through)
    hits: int = 0           # contacts this session, with a car or the wall
    hits_car: int = 0       # ... of them, with another car (the end-of-race list of contacts per driver, app/results.py)
    hits_by: dict = field(default_factory=dict)   # {steam id: [with a car, with the wall]}: who sat in the car AT THE TIME (a shared car of an endurance race has several drivers)
    speed_kmh: float = 0.0  # now (last position packet)
    acsp_guid: str = ""   # the Steam ID acServer reports for this car (on a shared car always the FIRST of its list); `guid` is who really sits in it once his script said so (`claim`)
    verified: bool = True   # False on a shared car until the driver's own script says who he is
    stints: list[dict] = field(default_factory=list)   # who sat in this car and for how long this session: [{"guid", "name", "start", "end"}] (epoch s; end None = still there). Endurance reads it (app/endurance.py)


class LiveBoard:
    """Fed by `ACSPClient._apply`; read by `app.live.acsm` (ACSM-compatible JSON)."""

    def __init__(self) -> None:
        self.slot_guids: dict[int, tuple[str, ...]] = {}   # {shared car id: the Steam IDs that may sit in it} (app/endurance.py)
        self.session: dict = {}  # last new_session / session_info event
        self.session_at = 0.0  # wall clock when it arrived: elapsed time keeps running from there
        self.keep_next = False  # the drivers of the kept practice (app/practicekeep.py) were seeded: the next practice session does not wipe them
        self.drivers: list[Driver] = []
        self.shared: frozenset[int] = frozenset()  # the car ids shared by several drivers (a GUID «a;b» in the entry list, app/endurance.py): one car, whoever sits in it
        self._sector_track: dict[int, dict] = {}  # car_id -> {"last_t", "last_s", "t_start", "t_s1", "t_s2", "pending"}
        self._lap_invalid: dict[int, object] = {}  # car_id -> the lap in progress was ruled invalid by the manager (DRS used while closed, in practice / qualifying): it is not a valid lap when completed (acServer's own table does not know it)
        # the live page's feed (lists replaced or appended whole: a reader on another thread copies them with a slice)
        self.events: list[dict] = []    # {"id", "at" (epoch s), "kind", "name", ...}: best | personal | cut | contact | wall | join | leave | session
        self.contacts: list[dict] = []  # {"at", "x", "z", "car" (bool: with a car, else the wall), "name", "speed"}
        self._event_id = 0
        self._pairs: dict[frozenset, float] = {}   # two cars that touched -> when: both report the same contact, it is counted once
        # race gaps: progress = laps counted here (spline wraps) + spline; _marks[car][point] = when the car passed that point of its race
        self._wraps: dict[int, int] = {}
        self._last_spline: dict[int, float] = {}
        self._marks: dict[int, dict[int, float]] = {}
        self.grid: dict[int, int] = {}   # car_id -> place on the grid (by spline before anybody crossed the line); frozen at the first crossing
        self._grid_frozen = False
        self._inv_lock = threading.Lock()  # the mark is set from a request thread and everything that decides whose it is (a new session, a connection, a lap) runs on the event loop: the check of the driver and the mark, and every change of who sits in a slot with its clearing, are one step under this lock

    def has_kept(self) -> bool:
        return self.keep_next or any(d.kept_ms for d in self.drivers)

    @staticmethod
    def _reset(d: Driver) -> None:
        d.best_ms = d.last_ms = d.laps = d.total_ms = d.kept_ms = 0
        d.best_splits, d.best_sectors, d.last_splits = [], [], None
        d.top_kmh = 0.0
        d.valid_laps, d.best_valid_ms = None, 0
        d.last_cuts = d.hits = d.hits_car = 0
        d.hits_by = {}

    def drop_kept(self) -> None:
        """The kept practice does not belong to this session: its drivers go (one already back on track starts from zero)."""
        self.keep_next = False
        self._sector_track.clear()
        self.drivers = [d for d in self.drivers if d.connected]
        for d in self.drivers:
            if d.kept_ms:
                self._reset(d)

    def invalidate_lap(self, car_id: int) -> bool:
        """The manager rules the lap `car_id` is driving invalid (it still counts as a lap, never as a valid one). True when it was not already: the caller says it once per lap."""
        with self._inv_lock:
            if self._by_car(car_id) is None or car_id in self._lap_invalid:
                return False
            self._lap_invalid[car_id] = True
            return True

    def _event(self, kind: str, now: float, d: Driver | None, **extra) -> None:
        self._event_id += 1
        ev = {"id": self._event_id, "at": round(now, 1), "kind": kind, "name": d.name if d else "", "car": d.model if d else "", **extra}
        self.events = (self.events + [ev])[-EVENTS_MAX:]

    def _progress(self, car_id: int) -> float | None:
        d, w = self._by_car(car_id), self._wraps.get(car_id)   # (read from a request thread: one look at the dict, which a new session replaces)
        return None if d is None or w is None else w + d.spline

    def _forget_slot(self, car_id: int) -> None:
        """The slot changed hands (or emptied): its race progress is not the next driver's."""
        for m in (self._wraps, self._marks, self._last_spline):
            m.pop(car_id, None)

    def _race_progress(self, car_id: int, spline: float, now: float) -> None:
        """Count the line crossings of a car (spline 0.9.. -> ..0.1) and note when it passed each of the MARKS points.
        The count starts from the laps acServer has given the car (a car joining late or back from a reconnection is not lap 0): wraps = laps + 1 once past the line,
        laps alone before a first crossing (the grid behind the line). ponytail: a teleport from the end of the lap to its start counts as a crossing (5 Hz positions make it rare),
        and a car that reconnects in the second half of its FIRST lap is taken for one still before the line (one lap behind) until its next crossing.
        The race order is the official one (laps, then total time), so a pass in the middle of a lap shows at the line; until then that pair has no gap (never a negative one)."""
        d = self._by_car(car_id)
        last = self._last_spline.get(car_id)
        self._last_spline[car_id] = spline
        if last is None or car_id not in self._wraps:
            laps = d.laps if d else 0
            self._wraps[car_id] = laps + (0 if laps == 0 and spline >= 0.5 else 1)
        elif last > 0.9 and spline < 0.1:
            self._wraps[car_id] += 1
            self._grid_frozen = True
        if not self._grid_frozen:   # before the start: places by where they stand (a car just past the line is ahead of one just before it)
            ahead = sorted(self._last_spline, key=lambda c: -(self._last_spline[c] + (1 if self._last_spline[c] < 0.5 else 0)))
            self.grid = {c: i + 1 for i, c in enumerate(ahead)}
        p = int((self._wraps[car_id] + spline) * MARKS)
        marks = self._marks.setdefault(car_id, {})
        if p in marks:
            return
        prev = max(marks) if marks else None
        if prev is not None and 0 < p - prev <= MARKS // 4:   # points passed between two packets (a short lap): their time is interpolated, so the car behind finds them
            t_prev = marks[prev]
            for k in range(prev + 1, p):
                marks[k] = t_prev + (now - t_prev) * (k - prev) / (p - prev)
        marks[p] = now
        if len(marks) > 2 * MARKS:   # a lap and a bit is all a gap needs
            for k in sorted(marks)[: len(marks) - int(1.5 * MARKS)]:
                del marks[k]

    def _gap(self, behind: int, ahead: int, now: float) -> tuple[int | None, int]:
        """(ms, laps) between two cars: laps > 0 when `ahead` is that many laps in front, else ms = when `behind` reached its point minus when `ahead` passed it."""
        pb, pa = self._progress(behind), self._progress(ahead)
        if pb is None or pa is None:
            return None, 0
        if pa - pb >= 1.0:
            return None, int(pa - pb)
        p = int(pb * MARKS)   # (its latest point: noted on its last packet)
        ta = self._marks.get(ahead, {}).get(p)
        tb = self._marks.get(behind, {}).get(p)
        if ta is None or tb is None:
            return None, 0
        return max(0, round((tb - ta) * 1000)), 0

    @staticmethod
    def _open_stint(d: Driver, now: float) -> None:
        """The driver now in the car starts a stint, unless it is the one who already has it open (a sweep's answer about the same driver)."""
        if d.stints and d.stints[-1]["end"] is None:
            if d.stints[-1]["guid"] == d.guid:
                return
            d.stints[-1]["end"] = now   # (another driver took the car without a close: his stint ends where this one starts)
        if d.connected:
            d.stints.append({"guid": d.guid, "name": d.name, "start": now, "end": None, "verified": d.verified})

    @staticmethod
    def _close_stint(d: Driver, now: float) -> None:
        if d.stints and d.stints[-1]["end"] is None:
            d.stints[-1]["end"] = now

    def claim(self, car_id: int, guid: str, name: str, now: float) -> bool:
        """The driver's own script says who is in this SHARED car (acServer only gives the first Steam ID of its list). True when it is accepted: the guid must be one of the car's list, and the
        stint in progress must be the provisional one (unverified) or the same driver's. A different VERIFIED driver in the car is a conflict (two scripts claiming one car): refused."""
        if car_id not in self.shared or guid not in self.slot_guids.get(car_id, ()):
            return False
        with self._inv_lock:
            d = self._by_car(car_id)
            if not d:
                return False
            if d.verified and d.guid != guid:
                return False
            open_st = d.stints[-1] if d.stints and d.stints[-1]["end"] is None else None
            if open_st is not None:
                open_st["guid"], open_st["verified"] = guid, True
                if name:
                    open_st["name"] = name
            d.guid, d.verified = guid, True
            if name:
                d.name = name
        return True

    def _by_car(self, car_id: int) -> Driver | None:
        """Newest driver that used this car slot (slots are reused by whoever joins next)."""
        return next((d for d in reversed(self.drivers) if d.car_id == car_id and d.connected), None)

    def _track_sectors(self, car_id: int, s: float, now: float) -> None:
        B1, B2 = 1.0 / 3.0, 2.0 / 3.0
        st = self._sector_track.get(car_id)
        if st is None:
            self._sector_track[car_id] = {"last_t": now, "last_s": s, "t_start": None, "t_s1": None, "t_s2": None, "pending": None}
            return

        t_prev, s_prev = st["last_t"], st["last_s"]
        dt = now - t_prev
        st["last_t"], st["last_s"] = now, s

        if dt <= 0 or dt > 3.0:  # hole in telemetry or clock jump
            st.update(t_start=None, t_s1=None, t_s2=None, pending=None)
            return

        # Check wrap-around crossing at start/finish (1.0 -> 0.0)
        if s_prev > 0.85 and s < 0.15:
            step = (s + 1.0) - s_prev
            if 0 < step < 0.25:
                t_cross = t_prev + ((1.0 - s_prev) / step) * dt
                if st["t_start"] is not None and st["t_s1"] is not None and st["t_s2"] is not None:
                    dt1 = st["t_s1"] - st["t_start"]
                    dt2 = st["t_s2"] - st["t_s1"]
                    dt3 = t_cross - st["t_s2"]
                    total = t_cross - st["t_start"]
                    if dt1 > 0 and dt2 > 0 and dt3 > 0 and total > 0:
                        st["pending"] = (dt1 / total, dt2 / total)
                st["t_start"] = t_cross
                st["t_s1"] = None
                st["t_s2"] = None
            else:
                st.update(t_start=None, t_s1=None, t_s2=None, pending=None)
            return

        # Normal forward progress
        if s >= s_prev:
            step = s - s_prev
            if step > 0.25:  # teleport
                st.update(t_start=None, t_s1=None, t_s2=None, pending=None)
                return
            if s_prev < B1 <= s and st["t_start"] is not None:
                st["t_s1"] = t_prev + ((B1 - s_prev) / step) * dt
            if s_prev < B2 <= s and st["t_s1"] is not None:
                st["t_s2"] = t_prev + ((B2 - s_prev) / step) * dt
        else:
            if s_prev - s > 0.05:  # reverse or spin
                st.update(t_start=None, t_s1=None, t_s2=None, pending=None)

    def apply(self, e: dict, now: float | None = None) -> None:
        now = time.time() if now is None else now
        t = e["type"]
        if t in ("new_session", "session_info"):
            self.session, self.session_at = e, now
            if t == "new_session" and not (self.keep_next and e.get("session_type") == 1):  # each session starts its own table; whoever is still connected stays
                self.drop_kept()
                self._sector_track.clear()
                with self._inv_lock:
                    self.drivers = [d for d in self.drivers if d.connected]
                    for d in self.drivers:
                        self._reset(d)
                        d.stints = []   # (a new session counts the time at the wheel from its start)
                        self._open_stint(d, now)
                    self._lap_invalid.clear()
                self._wraps, self._marks, self._last_spline, self.grid, self._grid_frozen = {}, {}, {}, {}, False
                self.contacts, self.events = [], []
                self._event("session", now, None, session=e.get("name", ""), sessionType=e.get("session_type"))
            self.keep_next = False   # the first session event (new_session or the session_info that finds it) is the one the kept practice belongs to; a later one is another session
        elif t == "new_connection":
            here = self._by_car(e["car_id"])
            same = bool(e.get("answer") and here and e["driver_guid"] and e["driver_guid"] in (here.guid, here.acsp_guid))   # only acServer's ANSWER (car_info) about the same driver still in the slot: the manager asks every SWEEP_S
            shared = e["car_id"] in self.shared
            if not same:   # (it reset his sectors and his invalid lap every 10 s: no lap ever got its sectors, 2026-11-26; a real connection, even of the same driver, starts from nothing)
                self._sector_track.pop(e["car_id"], None)
                if not shared:
                    self._forget_slot(e["car_id"])   # (a shared car keeps its race progress: the car did not move, another driver sat in it)
            if shared:   # the car of a swap: its laps and its place stay, only the driver changes (never a driver of another car: a guid search would move him)
                old = next((d for d in reversed(self.drivers) if d.car_id == e["car_id"]), None)
            else:
                old = next((d for d in self.drivers if e["driver_guid"] and d.guid == e["driver_guid"] and d.car_id not in self.shared), None)
            d = old or Driver(car_id=e["car_id"])
            with self._inv_lock:
                d.car_id, d.connected = e["car_id"], True
                if same and shared:   # a sweep's answer about the car we already know: acServer says the first Steam ID of the list, it must not wipe who the driver's script claimed
                    d.model, d.skin = e["car_model"], e["car_skin"]
                    self._open_stint(d, now)
                    return
                d.name, d.guid = e["driver_name"], e["driver_guid"]
                d.acsp_guid, d.verified = e["driver_guid"], not shared   # (a shared car: unverified until his script says who he is)
                d.model, d.skin = e["car_model"], e["car_skin"]
                if not old:
                    self.drivers.append(d)
                self._open_stint(d, now)
                if not same:
                    self._lap_invalid.pop(e["car_id"], None)   # (whoever sat there before leaves nothing behind)
            if not e.get("answer"):
                self._event("join", now, d)
        elif t == "connection_closed":
            self._sector_track.pop(e["car_id"], None)
            if e["car_id"] not in self.shared:
                self._forget_slot(e["car_id"])
            with self._inv_lock:
                d = self._by_car(e["car_id"])
                if d:
                    d.connected = False
                    self._close_stint(d, now)
                self._lap_invalid.pop(e["car_id"], None)   # (a lap ruled invalid does not follow the driver to his next slot)
            if d:
                self._event("leave", now, d)
        elif t == "car_update":
            cid = e["car_id"]
            d = self._by_car(cid)
            if d:
                d.pos, d.spline, d.pos_at = tuple(e["pos"]), e["spline_pos"], now
                d.speed_kmh = math.hypot(*e["velocity"]) * 3.6
                d.top_kmh = max(d.top_kmh, d.speed_kmh)  # ponytail: top speed of the session, ACSM gives it for the best lap
                if self.session.get("session_type") == RACE:
                    self._race_progress(cid, e["spline_pos"], now)
                self._track_sectors(cid, e["spline_pos"], now)
        elif t == "client_event":
            self._contact(e, now)
        elif t == "lap_completed":
            cid = e["car_id"]
            d = self._by_car(cid)
            lap_ms = e["laptime_ms"]
            lap_splits: list[int] | None = None
            st = self._sector_track.get(cid)
            if st and 0 < lap_ms < NO_TIME:
                pending = st.pop("pending", None)
                if pending:
                    r1, r2 = pending
                    s1 = round(r1 * lap_ms)
                    s2 = round(r2 * lap_ms)
                    s3 = lap_ms - (s1 + s2)
                    if s1 > 0 and s2 > 0 and s3 > 0:
                        lap_splits = [s1, s2, s3]
                elif st["t_start"] is not None and st["t_s1"] is not None and st["t_s2"] is not None:
                    total = now - st["t_start"]
                    dt1 = st["t_s1"] - st["t_start"]
                    dt2 = st["t_s2"] - st["t_s1"]
                    dt3 = now - st["t_s2"]
                    if total > 0 and dt1 > 0 and dt2 > 0 and dt3 > 0:
                        s1 = round((dt1 / total) * lap_ms)
                        s2 = round((dt2 / total) * lap_ms)
                        s3 = lap_ms - (s1 + s2)
                        if s1 > 0 and s2 > 0 and s3 > 0:
                            lap_splits = [s1, s2, s3]
                    st["t_start"] = now
                    st["t_s1"] = None
                    st["t_s2"] = None

            race = self.session.get("session_type") == RACE   # (in a RACE the server's table carries each car's TOTAL time in `laptime`, not its best lap: measured on staging 2026-12-14, best = 915803 ms = the total. The best lap is the quickest we saw)
            if d:
                d.last_ms, d.laps = lap_ms, d.laps + 1
                if d.stints and d.stints[-1]["end"] is None:
                    d.stints[-1].setdefault("laps", []).append(now)   # (when the line was crossed: the endurance's lap of grace)
                d.last_splits = lap_splits
                d.total_ms += lap_ms
                with self._inv_lock:
                    ruled_invalid = self._lap_invalid.pop(e["car_id"], None) is not None   # (read and clear in one step: it was for the lap that just ended)
                valid = e.get("cuts", 0) == 0 and 0 < lap_ms < NO_TIME and not ruled_invalid
                d.last_cuts = int(e.get("cuts", 0) or 0)
                if 0 < lap_ms < NO_TIME:
                    session_best = min((x.best_valid_ms for x in self.drivers if 0 < x.best_valid_ms < NO_TIME), default=0)
                    if not valid:
                        self._event("cut" if d.last_cuts else "invalid", now, d, lapMs=lap_ms, cuts=d.last_cuts)   # (invalid: ruled so by the manager, e.g. DRS used while closed)
                    elif not session_best or lap_ms < session_best:
                        self._event("best", now, d, lapMs=lap_ms)
                    elif 0 < d.best_valid_ms < NO_TIME and lap_ms < d.best_valid_ms:
                        self._event("personal", now, d, lapMs=lap_ms)
                d.valid_laps = (d.valid_laps or 0) + valid
                if valid:
                    d.best_valid_ms = min(d.best_valid_ms or NO_TIME, lap_ms)
                    if lap_splits:
                        d.best_sectors = [min(a, b) for a, b in zip(d.best_sectors, lap_splits)] if len(d.best_sectors) == 3 else list(lap_splits)
                if not e.get("leaderboard") or race:  # fallback if acServer emits no leaderboard rows
                    if 0 < lap_ms < NO_TIME:
                        old_best = d.best_ms
                        d.best_ms = min(x for x in (d.best_ms, lap_ms, d.kept_ms) if x)   # (the quickest of what it had, the lap and the kept practice)
                        if lap_splits and (d.best_ms == lap_ms or d.best_ms != old_best or not d.best_splits):
                            d.best_splits = lap_splits
            for row in e["leaderboard"]:  # the server's own table: best lap and lap count of every car
                r = self._by_car(row["car_id"])
                if r:
                    r.laps = max(r.laps, row["laps"])
                    if not race and 0 < row["laptime_ms"] < NO_TIME:
                        old_best = r.best_ms
                        r.best_ms = min(row["laptime_ms"], r.kept_ms) if r.kept_ms else row["laptime_ms"]
                        if row["car_id"] == cid and lap_splits and (r.best_ms == row["laptime_ms"] or r.best_ms != old_best or not r.best_splits):
                            r.best_splits = lap_splits

    def _contact(self, e: dict, now: float) -> None:
        d = self._by_car(e["car_id"])
        other = self._by_car(e["other_car_id"]) if e.get("other_car_id") is not None else None
        with_car = e.get("event_type") == COLLISION_WITH_CAR
        if with_car:
            pair = frozenset((e["car_id"], e.get("other_car_id")))
            self._pairs = {k: v for k, v in self._pairs.items() if now - v < 2.0}
            if pair in self._pairs:
                return   # the other car's report of the same contact
            self._pairs[pair] = now
        speed = round(float(e.get("speed") or 0))
        if with_car:   # a contact says how fast they CLOSED on each other (the trails of both); with no trail it says no speed at all, never the reporting car's own
            speed = round(e["rel_kmh"]) if e.get("rel_kmh") is not None else 0
        for x in (d, other):
            if x:
                x.hits += 1
                x.hits_car += 1 if with_car else 0
                if x.guid:
                    x.hits_by.setdefault(x.guid, [0, 0])[0 if with_car else 1] += 1
        wp = e.get("world_pos") or [0.0, 0.0, 0.0]
        self.contacts = [c for c in self.contacts if now - c["at"] < CONTACT_KEEP_S][-(CONTACTS_MAX - 1):] + [
            {"at": round(now, 1), "x": wp[0], "z": wp[2], "car": with_car, "name": d.name if d else "", "speed": speed}]
        self._event("contact" if with_car else "wall", now, d, other=other.name if other else "", speed=speed)

    def elapsed_ms(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        return int(self.session.get("elapsed_ms", 0) + max(0.0, now - self.session_at) * 1000)

    def _entry(self, d: Driver, position: int, extra: dict | None = None) -> dict:
        best_lap = (d.best_ms * NS) if 0 < d.best_ms < NO_TIME else 0
        last_lap = (d.last_ms * NS) if 0 < d.last_ms < NO_TIME else 0
        best_valid = (d.best_valid_ms * NS) if 0 < d.best_valid_ms < NO_TIME else 0
        splits = {
            "0": {"SplitTime": d.best_splits[0] * NS, "Cuts": 0},
            "1": {"SplitTime": d.best_splits[1] * NS, "Cuts": 0},
            "2": {"SplitTime": d.best_splits[2] * NS, "Cuts": 0},
        } if len(d.best_splits) == 3 and 0 < d.best_ms < NO_TIME else {}
        potential = sum(d.best_sectors) * NS if len(d.best_sectors) == 3 else 0   # (ours, not ACSM's) the best sectors added up
        return {
            "CarInfo": {
                "DriverName": d.name, "DriverGUID": d.guid, "DriverInitials": "", "TeamName": "",
                "CarModel": d.model, "CarSkin": d.skin, "CarID": d.car_id, "RaceNumber": 0,
            },
            "IsInPits": False,  # ACSP does not say
            "Position": position,
            "Split": "",
            "Ping": 0,  # ACSP does not say
            "TotalNumLaps": d.laps,
            "Cars": {
                d.model: {
                    "BestLap": best_lap, "LastLap": last_lap, "NumLaps": d.laps,
                    "TotalLapTime": d.total_ms * NS, "BestLapSplits": splits, "TopSpeedBestLap": round(d.top_kmh),
                    **({"PotentialLap": potential} if potential else {}),
                    **({"ValidLaps": d.valid_laps, "BestValidLap": best_valid} if d.valid_laps is not None else {}),   # (ours, not ACSM's: the lobby page shows the valid laps and the quickest of them)
                }
            },
            "LastPos": {"X": d.pos[0], "Y": d.pos[1], "Z": d.pos[2]},
            **({"LastPosAt": round(d.pos_at, 3)} if d.pos_at else {}),   # (ours, not ACSM's: when that position came in)
            "NormalisedSplinePos": d.spline,
            "SteerAngle": 0, "DRSActive": False, "BlueFlag": False,
            # (ours, not ACSM's: the live page) contacts this session, cuts of the last lap, speed now
            "Hits": d.hits, "LastLapCuts": d.last_cuts, "SpeedKmh": round(d.speed_kmh),
            "Stopped": d.connected and d.speed_kmh < STOP_KMH,
            **(extra or {}),
        }

    def leaderboard(self, now: float | None = None) -> dict:
        """The subset of ACSM's `leaderboard.json` that the league site and telemetry backend read."""
        s = self.session
        race = s.get("session_type") == RACE
        order = sorted(self.drivers, key=lambda d: (-d.laps, d.total_ms)) if race else []
        pos = {id(d): i + 1 for i, d in enumerate(order)}

        now = time.time() if now is None else now
        extra: dict[int, dict] = {}   # race only: gap to the leader / interval to the car ahead (ms, or whole laps), places won since the grid
        for i, d in enumerate(order):
            x = extra.setdefault(id(d), {})
            g = self.grid.get(d.car_id)
            if g and d.connected:
                x["PosChange"] = g - (i + 1)
            if i and d.connected:
                for key, ahead in (("Gap", order[0]), ("Interval", order[i - 1])):
                    ms, laps = self._gap(d.car_id, ahead.car_id, now) if ahead.connected else (None, 0)
                    if laps:
                        x[key + "Laps"] = laps
                    elif ms is not None:
                        x[key + "Ms"] = ms

        def group(connected: bool) -> list[dict]:
            return [self._entry(d, pos.get(id(d), 0), extra.get(id(d))) for d in self.drivers if d.connected == connected]

        return {
            "ServerName": s.get("server_name", ""), "Track": s.get("track", ""), "TrackConfig": s.get("track_config", ""),
            "Name": s.get("name", ""), "Type": s.get("session_type", 0), "Time": s.get("time_min", 0),
            "Laps": s.get("laps", 0), "ElapsedMilliseconds": self.elapsed_ms(now),
            "AmbientTemp": s.get("ambient_temp"), "RoadTemp": s.get("road_temp"),
            "ConnectedDrivers": group(True), "DisconnectedDrivers": group(False),
            "Events": self.events[:], "Contacts": [c for c in self.contacts[:] if now - c["at"] < CONTACT_KEEP_S],   # (ours: the live page's feed and map)
        }
