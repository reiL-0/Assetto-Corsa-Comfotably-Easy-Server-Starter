"""Live race control of one server: the flag the director shows, a VIRTUAL SAFETY CAR (VSC) with its pace and the drive-throughs still to be served.

Plain state, no I/O: `RaceControl` is what the director (a steward in Control AC) sets and what the CSP hub script on every client reads (GET /servers/{id}/race-state, through the
website's /api/csp/state). The manager is the only authority: the client shows the flag, limits its pace and sets the game's own penalty; a modified client can ignore it, so nothing
here is a sanction by itself (the penalties of the result stay in app/penalties.py).

A yellow flag is only a flag. A VSC (power cut smoothly by the hub from the start, throttle only, no brake) and an FCY (full course yellow: controls untouched during the grace, braked gradually
after it) are the two things that limit speed, and are judged the same way: every driver first gets `grace_s` seconds (20 by default) to slow to `pace_kmh` by themselves; when the grace ends,
anybody still over `pace_kmh + tolerance_kmh` -- judged by the MEDIAN of the manager's own speed samples of the last 1.5 s of the grace (ACSP, ~5 Hz, so one lost packet does not decide it)
-- gets the penalty set for this VSC (none or a drive-through of N laps), once per VSC; the hub then brings every car down to the pace gradually and keeps it there. A car the hub says
is in the pit lane is exempt: only a "yes" counts and it lasts a few seconds, so nobody can cancel another driver's exemption (the hub is untrusted: a liar only escapes the penalty, the
speeds stay on record). `rev` rises on every change. Lives in memory: gone when the server stops; `state_of` resets it when the session changes.

NASCAR keeps a live-editable NEXT_SESSION delay (10 min initially, 0..60 min), also while disarmed. Configuration updates it atomically with the distance.
The finish monitor captures it in `next_at` when the field finishes; later delay edits do not move an existing deadline.
"""

from __future__ import annotations

import itertools
import logging
import json
import math
import statistics
import threading
import time
import uuid
from copy import deepcopy
from typing import NamedTuple

from app.config import settings
from app.ladder import STOPGO_MAX_S, decode_step
from app.live import trackshape
from app.live import (
    autoflags as flag_rules,
    caution as caution_rules,
    fieldrec,
    giveback as giveback_rules,
    incidents as incident_rules,
    nopass as pass_rules,
    pacejudge as pace_rules,
    raceaudit,
    sectors as delta_rules,
)
from app.live.autoflags import AutoFlags
from app.live.caution import Caution
from app.live.drs import GRACE_S, Drs
from app.live.flagpace import Pace
from app.live.giveback import GiveBack
from app.live.incidents import MOVING_KMH, STOP_KMH, NeutralizationWatch, Watch
from app.live.nopass import PassJudge
from app.live.pacejudge import PaceDeltaJudge
from app.live.sectors import DeltaJudge, RefLaps, SectorClock
from app.live.nascar import BREAK, CAUTION, Nascar, STAGES_DEFAULT

log = logging.getLogger("acmanager.nascar")

# Penalty and VSC ids only ever rise, across sessions and manager restarts (they start at the clock): the hub applies each penalty id once, and a client that stays connected through a
# session change must never see an id it has already used come back for something else.
_penalty_ids = itertools.count(int(time.time()))
_vsc_ids = itertools.count(int(time.time()))
_notice_ids = itertools.count(int(time.time()))   # like the penalty ids: the hub shows each notice id once, so an id must never come back for another text
_lock = threading.RLock()   # the API runs in worker threads and the monitor in the event loop: every change and read of a state goes through it

FLAGS = ("green", "yellow", "vsc", "fcy", "white", "checkered")
SLOWING = ("vsc", "fcy")   # the flags with a pace, a grace and a judgement: a VSC cuts the power smoothly from the start, an FCY (full course yellow) brakes the car once the grace is over
PACE_MIN, PACE_MAX = 30, 250     # km/h a VSC may ask for
GRACE_MIN, GRACE_MAX, GRACE_DEFAULT = 3, 60, 20
TOL_MAX, TOL_DEFAULT = 30, 5     # km/h over the pace that are still forgiven when the grace ends
VSC_FACTOR = 1.35                 # the minimum time of a sector in a delta VSC: this times the best clean lap of the car model (F1 asks for about this much more than a racing lap)
WARN_DEFAULT, WARN_MIN, WARN_MAX = 2, 1, 5   # warnings (sectors under the limit in a row) before the first breach of a VSC by sectors; the director sets it
SEVERE_DEFAULT_S, SEVERE_MAX_S = 10, 60      # the severe penalty (seconds added to the race result, as a proposal for the director): after the warnings are spent and as many more come; 0 = none
DEFAULT_PENALTY = {"kind": "pits", "laps": 3, "warnings": WARN_DEFAULT, "severe_s": SEVERE_DEFAULT_S}   # a VSC / FCY that nobody configured: the drive-through (3 laps to serve it), never a disqualification
LAPS_MAX = 5                     # laps a car gets to serve a drive-through (the game enforces it: pit-lane pass clears it, running out sends the car to the pits)
PIT_EXEMPT_FOR = 4.0             # s a "I am in the pit lane" report counts for
NEXT_SESSION_DELAY = 600        # s; initial delay to keep the finished race and results visible
NOTICE_TTL, NOTICE_MAX = 10, 64   # s a notice stays on screen (the hub counts it from when it first sees it); how many are kept at once
DRIVER_PITS_FOR = 15.0               # s a pit-lane report keeps a car marked «boxes» in the director's table (the hub reports the entry, not the whole stay)
PITSPEED_GAP_S = 20.0               # s at least between two pit-lane speed sanctions of one car, and the hub has to report a new pit-lane entry in between (one per pass)
HOLD_TTL = 3600                   # a `hold` notice (the free pass, the restart call...) stays on screen the whole caution: it is dropped when the flag leaves the cautions or when its tag is replaced (the TTL is only a ceiling)
HUB_SILENT_S = 12.0              # a hub that has not spoken for this long (its pit report comes every 3 s under a caution) has lost the link: see hub_blind
CUT_DT_LAPS = 3                 # laps to serve the drive-through of a cuts ladder step 0 (served = the hub reports the car in the pit lane afterwards)
VIOLATION_LAPS = 3              # laps a car gets to serve the drive-through for passing under a caution
INVOLVED_FOR = 15.0              # s a contact makes a car 'involved' in a caution that follows
PACE_STUCK_KMH = 10.0           # the pace car leading a caution slower than this is not leading: stuck, spun, or a bot gone wrong
PACE_STUCK_S = 20.0             # ... for this long (a hiccup, a brake for a car on the line, is not a fault) and it is sent to the pits by itself
PACE_LEAVE_S = 60.0             # a pace car called out that has not moved yet (it is in the pits, leaving) gets this long before it counts as stuck
PACE_SILENT_S = 15.0            # no fresh update of the pace car for this long (the bot died, the client froze, it left) and the same
PACE_CAR_KMH = 120              # km/h the pace car leads at when nobody says otherwise
AUTO_MAX_AGE_S = 3.0              # the automatic flags of a screen are not served from a look older than this
PIT_RECENT = 30.0                # s after its last 'I am in the pit lane' report a car still counts as having been in the pits (caution procedures)
PITS_OPEN_LAP = 1                 # caution laps (as counted by caution_lap: 0 is the first, partial crossing) after which the pit lane opens by itself: the first full lap is the field lining up
CAUTION_MIN_LAPS, CAUTION_MAX_LAPS = 2, 6   # laps the pace car leads under a caution before the automatic 'to go' (earliest / latest: if the track is not clear by the last one the director takes over). 2 = the shortest caution is 3 laps: crossing 1 the pit lane opens + "two to go", crossing 2 "one to go" (the pace car comes in), crossing 3 the green -- owner 2026-11-30: 5 laps (~500 s on an oval) was too long
BUNCH_M_PER_CAR = 30.0           # m of line each car takes behind the pace car under a caution ...
BUNCH_MIN_FRAC = 0.15            # ... and at least this much of a lap: the field is lined up when every running car is within that of the pace car (a car that pitted or spun has to catch the tail before the "one to go")
SC_INCIDENT_COOLDOWN_S = 120.0     # minimum interval after an automatic SC ends before another can deploy
START_HOLD_STEP_S: dict[int, float] = {}   # server id -> seconds between the rows of the orderly start (0 / absent = off): what the director chose, kept across sessions (in memory)
START_HOLD_MOVE_KMH = 5.0          # a car over this speed after the start was armed = the green light went: the rows count from there
START_HOLD_LIGHTS_MARGIN_S = 2.0   # after the session's wait time (the countdown) the lights are out even if nobody has been seen moving (an absent P1 / P2 must not hold the field)
START_HOLD_MAX_S = 30.0            # the orderly start is over this long after it began, whatever the rows say (the hub also lets go when the state stops saying it)
START_HOLD_ARMED_MAX_S = 100.0     # armed and nobody ever moved (the countdown is 60 s; first row away or absent): it lets go, so an absent P1/P2 cannot hold the rest
FORMATION_MODE: dict[int, str] = {}   # server id -> "f1" (formation lap, back to the grid, a standing start); absent = "nascar" (the pace car pits and the green comes on the restart line): the director's choice, in memory
PACE_ADAPT: set[int] = set()          # servers whose pace car adapts its speed to the gap of the field behind it (the director's choice, in memory)
F1_LEAD_DONE = 0.75               # laps the leader has driven when the pace car is told to come in (the pit entry is before the line)
F1_LAP_MIN = 0.8                  # a car counts as back on the grid only after it drove this much of the formation lap
F1_GRID_FROM = 0.96               # without grid boxes: a car standing within this much of the line (1 - 0.96 = 4 % of the lap) on either side is back on the grid (many tracks have the grid PAST the line: 0.02)
F1_GRID_NEAR_M = 50.0             # with grid boxes: a car standing this close to its own box is back on the grid (the lap fraction says nothing of where the grid is; out of the box but this close = formed, and BOX_TOL_M judges it)
F1_STILL_KMH, F1_STILL_S = 3.0, 2.0   # standing = under this speed for this long
F1_GO_DELAY_S = 4.0               # from every car formed to the green
F1_REGROUP_MAX_S = 90.0           # s of regroup: past this the start goes on by itself (no director): the cars not in place start from the pits (with grid boxes) or the green comes anyway
BOX_TOL_M = 1.5                   # F1 start with grid boxes: a car that stands further than this from its own box when the field is formed is out of position
GRID_BOX_PENALTY_S = 5            # ... and that costs this much on the race result (F1: 5 s)
PACE_ADAPT_HYST_KMH = 3           # the adaptive pace moves only by at least this much


def rolling_mode(session: dict | None) -> str:
    """How a race of this applied session starts: a NASCAR one is always rolling (nascar); the rest what `rolling` says (absent = off)."""
    s = session or {}
    return "nascar" if s.get("nascar") else (s.get("rolling") or "off")


def formation_style(server_id: int, session: dict | None) -> str:
    """Put the applied session's start style in FORMATION_MODE (which rolling start) and return it (is there one: the Instance's `rolling`). Start and adopt call it BEFORE the server's UDP opens: the first `new_session` already needs it."""
    mode = rolling_mode(session)
    if mode == "f1":
        FORMATION_MODE[server_id] = "f1"
    else:
        FORMATION_MODE.pop(server_id, None)
    return mode


def load_rolling(server_id: int, inst: object, session: dict | None) -> None:
    """The same for a live instance (an apply that changed the style)."""
    inst.rolling = formation_style(server_id, session)


FORMATION_LAPS = 0                # crossings after the first one at which the pace car gets the 'one to go' in a rolling start: 0 = at the first (the pit entry is before the line, so the formation lap that follows ends in the pits and the green comes at the next crossing)
GO_ARM_FROM, GO_ARM_TO = 0.25, 0.75   # of a lap: after "one to go" the car that takes the restart has to be seen in this stretch before its next crossing can bring the green
RACE_TYPE = 3                     # ACSP session_type of a race
STOPGO_KMH = 2.0                  # a stop and go counts only while the car is slower than this (the owner's threshold); at 2 km/h or more the count goes back to 0
STOPGO_GAP_S = 4.0                # two still readings further apart than this are not "seconds in a row" (a lost report must not count as time stood)
STOPGO_TOL_S = 1.2                # the hub reports every ~1.2 s, so the first still reading comes up to that late: a stop and go is served at `need` minus this (at least half of it), else a driver who leaves when his clock says N/N loses it
DT_STOP_KMH = 5.0                 # a car this slow in the pit lane has stopped: a stop (tyres, fuel, repairs) is not a drive-through
BLUE_ROOM_LATE_M = 100   # m into a straight at which the car shown a blue flag still has «the whole straight» ahead (the count ran out as it came out of the corner)
PIT_CLEAR = 6.0                  # s after a pit-lane report during which a standing car is not a stopped car on the track (two reports of the hub)
STANDING = 5.0                   # km/h under which a car is standing (a spun or parked car is not a violator)


class TrackClear(NamedTuple):
    stopped: list[int]
    involved: set[int]
    missing: list[int]
    slow: tuple[int, ...] = ()

    @property
    def clear(self):
        return not self.stopped and not self.involved and not self.missing and not self.slow


def adaptive_pace(base: int, gap_m: float | None, prev: int | None = None) -> int:
    """The speed the pace car leads at, from the gap to the car right behind it: the field stretches (> 80 m) it eases to 75 % of `base`, > 50 m to 90 %, bunches up (< 15 m) it goes a little faster (115 %), otherwise `base`.
    Within PACE_MIN..PACE_MAX, and it only changes by at least PACE_ADAPT_HYST_KMH from the last one (no flutter). No gap known: the base."""
    if gap_m is None:
        return base
    f = 0.75 if gap_m > 80 else 0.9 if gap_m > 50 else 1.15 if gap_m < 15 else 1.0
    kmh = int(max(PACE_MIN, min(PACE_MAX, round(base * f))))
    return prev if prev is not None and abs(kmh - prev) < PACE_ADAPT_HYST_KMH else kmh


def red_reference(progress: dict[int, float], lap_times: dict[int, dict[int, float]]) -> dict | None:
    """The F1 way to take the order after a red flag: not where each car was caught, but the order at the LAST LINE that every car of the leader's lap had crossed (if the leader has just crossed it and
    the rest not yet, the line before). `progress` = laps + spline of every running car (app/live/field.py); `lap_times` = lap number -> {car: wall time it crossed}. The lead lap is whoever is
    less than a lap behind the leader. Lapped cars keep their place after them (by progress): they do not get the lap back. None = no full lap run yet (the restart is a start)."""
    if not progress:
        return None
    lead = max(progress.values())
    group = [c for c, p in progress.items() if p > lead - 1.0]
    lap = min(int(progress[c] // 1) for c in group)
    if lap < 1:
        return None
    at = lap_times.get(lap, {})
    front = sorted(group, key=lambda c: (at.get(c, math.inf), -progress[c]))   # (a car whose crossing was never seen falls back to its place on the track)
    rest = sorted((c for c in progress if c not in group), key=lambda c: -progress[c])
    synth = {c: lap - 0.0005 * i for i, c in enumerate(front)}   # (the order as a field of progress: what a caution freezes; the lead lap within a lap of its first, the lapped cars a lap or more behind it)
    synth.update({c: lap - 1.0 - 0.0005 * j for j, c in enumerate(rest)})
    return {"lap": lap, "order": front + rest, "progress": synth}


class RaceControl:
    def __init__(self, session_ref: object = None, clock=None) -> None:
        self.clock = clock or time
        self._audit_state = None
        self._audit_last_status = -1e9
        self._audit_gate = None
        self._seats: dict[int, str] = {}   # car -> the last driver seen in it
        self.audit_guids = {}
        self.audit_revision = None
        self.flag, self.pace_kmh = "green", None
        self.penalties: list[dict] = []
        self._pen_at: dict[int, float] = {}   # penalty id -> when it was listed (a pit pass that began later serves it)
        self.notices: list[dict] = []   # on-screen messages for the hub ({id, kind, text, to, until}); `to` = a car id, -1 = everybody
        self.stopgos: dict[int, dict] = {}   # car id -> a stop and go the director gave it: {id, need, acc, last, due}; the manager counts, from its own reading of the speed (add_stopgo / _stopgo_step)
        self.stopgo_settled: list[tuple[int, int, bool]] = []   # (LiveDue id, car, served) of the ones that ended; the route turns them into database rows and notices (take_stopgo_settled)
        self.rev, self.ts = 0, self.clock.time()
        self.cuts_session_key = uuid.uuid4().hex
        self.session_ref = session_ref   # the ACSP session object this state belongs to (a new session replaces it)
        self.server_id = 0               # (set by state_of)
        self.giveback: GiveBack | None = None   # the advantage gained off the track (app/live/giveback.py): only in a race of a league whose rule is on
        self.sectorclock, self.reflaps, self.deltajudge = SectorClock(), RefLaps(), DeltaJudge()   # the F1-style VSC (app/live/sectors.py): sector crossings, the best clean lap per car model, the delta judge
        self._seen: dict[int, float] = {}       # car -> stamp of the last packet fed to the sector clock (the monitor looks 4 times a second, the packets come 5)
        self.passjudge = PassJudge()            # no overtaking under a VSC / FCY (app/live/nopass.py): give the place back or the flag's penalty
        self.pacedelta = PaceDeltaJudge()       # the delta by speed of the cars with no reference lap (app/live/pacejudge.py): an FCY, or a VSC before its first clean lap
        self.pace = Pace()                      # the pace of every car for the blue flag (app/live/flagpace.py), fed by `lap_done`
        self.rules: dict | None = None          # the rules of the flags (app/rulebook.py, as dicts): set by the monitor from its cache (None: the defaults)
        self.blue_since: dict[tuple[int, int], float] = {}   # (car in front, quicker car behind) -> when this blue appeared (the field's clock): the time to let it through counts from here
        self.blue_ignored: set[tuple[int, int]] = set()      # the pairs whose present blue already cost an offence: one per appearance
        self.blue_from: dict[tuple[int, int], float] = {}    # pair -> the progress of the car shown the flag when it appeared (corners / laps counters)
        self.blue_epoch: dict[tuple[int, int], tuple] = {}
        self.blue_room: dict[tuple[int, int], bool | None] = {}
        self.blue_at: dict[int, float] = {}
        self.blue_geo: dict | None = None                    # the track's corners (app/live/trackshape.geometry), loaded by a request thread
        self.blue_geo_try = (None, 0.0)
        self.shared_cars: frozenset[int] = frozenset()      # endurance: the cars of several drivers (their mandatory stops count together)
        self.flag_count: dict[tuple, int] = {}               # (driver, flag kind) -> offences of this session (the n-th one picks the ladder step)
        self.conduct: dict[str, int] = {}                    # driver -> sanctions earned in this race (every flag, DRS, the cuts ladder): the black-and-white and the black flag come from it
        self.disqualified: set[str] = set()                  # drivers disqualified in this race (a black flag the director showed and they ignored): out of the server, and they cannot come back to it
        self.bw_shown: set[str] = set()                      # drivers who have the black-and-white flag
        self.black: dict[str, dict] = {}                     # driver -> {car, laps}: the black flag, and the laps he has left to come into the pits
        self.meatball: dict[str, dict] = {}                  # driver -> {car, laps}: the orange disc, and the laps he has left to come into the pits
        self._slow_since: dict[int, float] = {}              # car -> since when it runs far below the speed of the cars around it
        self.red_since: float | None = None                  # wall time the director showed the red flag (independent of the track flag: it goes with the chequered, white or green one; only `set_red(False)` withdraws it)
        self.damage: dict[int, tuple[int, float]] = {}       # car -> (damage % its own game reported, when): the orange disc (client evidence)
        self.red_laps: dict[int, int] = {}                   # car -> laps it has left to come into the pits under the red flag
        self.lap_times: dict[int, dict[int, float]] = {}      # completed lap number -> {car: wall time it crossed the line}: what the red flag's reference order is made from (the last 4 laps)
        self.pit_limit: dict | None = None                   # the pit-lane speed rule of this track ({limit_kmh, tolerance_kmh, penalty_s}, app/pitlimits.py); None = no rule
        self.pit_entry: float | None = None                  # where the pit lane begins on the lap (0..1), from the track's own files (app/pitentry.py); None = not known: the hub learns it
        self.pit_limit_gen = 0                               # moves when the director changes the limit: a database read that began before it must not publish its old value
        self.zones: list[dict] = []                          # the track's zones for the sector flags ({name, from, to}: app/live/trackzones.py), refreshed by request threads
        self.zones_key: tuple | None = None                  # (track, layout) the zones were read for: another track clears the flags
        self.sector_flags: dict[int, str] = {}               # zone index -> "yellow" | "double": the director's local flags, a notice on the hub only (nobody is judged)
        self.pit_limit_at = -1e9                             # when it was last read from the database (request threads refresh it)
        self._laps_of: dict[int, int] = {}                   # car -> its completed laps as the last lap_done said
        self._pitspeed_lap: dict[int, int] = {}              # car -> its completed laps when it was last sanctioned for the pit-lane speed
        self._pitspeed_at: dict[int, float] = {}             # car -> when it was last sanctioned for the pit lane speed (once per pass)
        self.ref_key: tuple[str, str] | None = None          # (track, layout) whose reference laps were read from the database (app/vscrefs.py)
        self.line_told: dict[str, str] = {}                  # hold tag -> the text of the order / "line up" notice on the screens now (a notice is only said again when its text changes)
        self.red_ref: dict | None = None                     # the F1 way: {"lap": n, "order": [cars]} = the last line every car of the leader's lap had crossed when the red flag came; the restart grid and the lap count come from it
        self.red_near: set[int] = set()                      # cars that were about to cross the line when the red came: that crossing is not a lap they could use to come in
        self._red_id = 0                                     # which red flag: the id the no-pass judge of the restart uses
        self.yellowjudge = PassJudge(15.0)                   # no overtaking under a plain yellow (the same judge as the VSC/FCY one, its own instance)
        self._yellow_id = 0
        self._was_yellow = False
        self._formation_moving = False                       # a formation is judged only from its launch: the order of a standing grid is not trusted
        self.flag_dt_open: dict[tuple, tuple[int, float]] = {}   # blue drive-throughs not served yet: due key -> (car, issued at)
        self.mpit_done: set[str] = set()                     # drivers whose mandatory stop (rule `mandatory_pit`) is made: by guid, so a reconnection keeps it
        self.mpit_compounds: dict[str, set[int]] = {}        # driver -> the tyre compounds his hub said he ran (before and after each tyre change): two of them for `two_compounds`
        self.mpit_charged: set[str] = set()                  # drivers already sanctioned for the mandatory stop: once per race
        self.flag_new: list[dict] = []                       # what the adapter has to tell the drivers (`take_flag_messages`): offences, the yellow's give-back, the discs and black flags
        self._neutral_end = 0.0                              # wall time the race was last not under green or white: a lap that began before it is not a clean lap
        self._pace_owner: dict[int, str] = {}                # slot -> the driver whose laps are in its pace
        self._pace_gen: dict[int, int] = {}                  # slot -> generation seen: a slot that changes hands forgets its pace
        self.oval = False                       # the layout is an oval (set by the monitor from the ACSP client): no danger warning
        self.autoflags = AutoFlags()            # blue flag and danger warning, SHADOW only (app/live/autoflags.py): decided and written down, shown to nobody; a new session starts a new one
        self.neutralization_rule = {"mode": "off"}
        self.neutralization_watch = NeutralizationWatch()
        self.race_t0: float | None = None   # wall clock of acServer's own start of this race (the lights), from its session clock (the monitor sets it every look); None = no clock wired (a bare state: armed)
        self.boxed: set[int] = set()   # cars standing in a pit box seen on this track (the manager's own reading, app/live/acsp.py in_box): in the pits whatever the hub says
        self.track_len: float | None = None
        self._moved: dict[int, tuple] = {}   # car -> its (generation, epoch) when it was last seen racing since the start: a car that never did (the grid, the garage, a spectator, a car back in its box by Escape) is no stopped car
        self._spins = {}  # session-owned local decisions; no local flag is emitted
        self._neutralization_flag = False
        self._neutralization_sc = False
        self._sc_cooldown_until = 0.0
        self.neutralization_excluded: set[int] = set()
        self.flag_modes = {k: "live" if settings.auto_race_control else "off" for k in ("blue", "danger", "yellow", "meatball", "black", "red")}   # off | live per automatic flag: the league's rulebook, set by the monitor from its cache (never `live` without a fresh reading)
        self.auto_off: set[str] = set()         # the director's kill switch per type (blue, danger): forces it off in real time; the director's choice outlives the session
        self.drs: Drs | None = None             # the DRS rules of the race (app/live/drs.py): set up by `drs_tick` while the league's rule is on
        self.gb_rule: dict | None = None        # {seconds, window_s}: set by the monitor from the league's rule (the cache: no database here)
        self.gb_names: dict[int, str] = {}      # car -> the name the banner shows for it (set by the monitor from the cars on the server)
        self.gb_owner: dict[int, str] = {}      # obligation id -> the Steam ID of the driver who owed the place when it opened (a slot can change hands)
        self.cuts_emitted: dict[str, int] = {}
        self._manual_dt_keys: set[tuple] = set()
        self.drs_dt_open: dict[tuple, tuple[int, float]] = {}   # DRS drive-throughs not served yet: due key (server, session, driver, window) -> (car, issued at)
        self.dt_open: dict[tuple, tuple[int, float]] = {}   # cut-ladder drive-throughs not served yet: due key -> (car, issued at)
        self.cuts_at: dict[str, float] = {}
        self.cuts_totals: dict[str, tuple[int, int]] = {}
        self.cuts_owners: dict[int, str] = {}
        self.cuts_server: dict[int, int] = {}   # car -> cuts the acServer counted in the laps it finished in this race (the authority: what the rulebook's rule counts)
        self.cuts_client: dict[int, int] = {}   # car -> excursions its own game reported (live: it does not wait for the lap to end; evidence, the driver's game could lie about it)
        self.nascar: Nascar | None = None
        self.caution: Caution | None = None   # the procedures of the caution being run (only with NASCAR armed), see app/live/caution.py
        self.watch = Watch()   # contacts and stopped cars: the proposal of a caution, and who is involved in one (app/live/incidents.py)
        self.pace_guid = ""                # the SteamID of the pace car's DRIVER: who it is, whatever slot he connects in (the director names a driver, not a car id; see app/racecontrol.py)
        self.pace_car: int | None = None   # the slot where that driver sits now (None while he is not on the server) (a real client with the hub script on autopilot, see static/csp/opr_hub.lua): never judged, never in the order
        self.pace_car_kmh = PACE_CAR_KMH
        self._pace_bad = None              # (kind, car, since) of the pace car's fault in progress: "stuck" / "silent" (see pace_watch)
        self._pace_moved = None            # the pace car (slot) that has been seen leading at speed since it came out; the stuck clock is shorter once it has
        self.pace_out = False              # the director deployed the pace car (pace_deploy) or a rolling start runs: no yellow brings it out by itself; it keeps leading while the caution lasts (yellow, VSC, FCY)
        self.pace_tp = False               # panic: the pace car was teleported to the pits (its hub / the bot jump to the box and park) until the next deployment or pace car
        self.pace_car_in = False           # the director called "to go": the pace car goes into the pits
        self.pace_park = False             # green with the pace car out, without "to go": return only, no restart procedure
        self.one_more = False              # "two to go" was called: the pace car does one more lap, and at its next crossing it becomes a "one to go" (pace_car_in)
        self.pace_car_pitted = False       # ...and its hub has said it is in the pit lane (the green waits for it)
        self.go_early = 0                  # crossings of the restart leader that came before go_armed (a second one brings the green anyway: if the progress never showed it mid-lap, the green must not wait for ever)
        self.go_armed = False              # after "one to go" the car that takes the restart has been seen in the middle of its lap: only then does its next crossing bring the green (so "one to go" is always a whole lap)
        self.blocked_crossings = 0         # restart-leader crossings that found the pace car not in the pits (after two the director is told: the green is manual)
        self.form_crossed: set[int] | None = None   # the cars that crossed the line since a crossing ended the formation lap: the field bunched behind the pace car crosses in the seconds after it, and that crossing closes the SAME lap (the green is the next one). None = the director sent the pace car in mid-lap: no lap to skip
        self.auto_pace = False     # the director's switch: every yellow (the director's, an incident's) brings the pace car out by itself; off (default) only pace_deploy does. A NASCAR race always does (the owner's rule: its caution is the pace car)
        self.auto_yellow = True    # the yellow comes out by itself on a pile-up or a stopped car (the director may turn it off: then it is only proposed)
        self._f1: dict | None = None       # the F1 rolling start: {phase: lap | regroup | count | restart, t, still: {car: since}, warned, go_at}; None in a NASCAR one
        self.grid_restart = False          # F1 start with grid boxes (the adapter sets it every look: the boxes of the field are known): the real start is a RESTART_SESSION (acServer's own lights)
        self.grid_held: set[int] = set()   # cars standing in their own grid box during the regroup: the hub keeps their brakes on (pit_hold)
        self.grid_near: dict[int, bool] = {}   # car -> within F1_GRID_NEAR_M of its own grid box, during the regroup (set by the adapter): when known, "back on the grid" is this, not the lap fraction
        self.pace_live: int | None = None  # the adaptive pace the pace car is told now (None = the configured one)
        self._hold_id, self._hold_armed, self._hold_go, self._hold_step = 0, None, None, 0.0   # the orderly start: its number, when it was armed, when the first car moved (monotonic), the step in s
        self.formation = False             # a rolling start is being run: the race begins under yellow behind the pace car (no Caution procedures, the NASCAR engine does not hear of it)
        self.lap_base = self.leader_laps_seen = 0   # leader laps run in the formation: the engine counts the race from the green
        self.caution_laps = -1             # laps the pace car (the leader when there is none) has done under this caution; -1 = the first crossing is still to come
        self.caution_notified = False      # the director was told that the track did not clear: the 'to go' is theirs
        self.stage_log: dict[int, list[str]] = {}   # NASCAR: stage number -> the steam ids in the order of the field when it ended (app/racecontrol.py `_record_stage`)
        self.finish_wait: set[int] | None = None
        self.last_lap_orig: dict | None = None               # the session's own laps/time_min before the director's white flag cut it to the last lap (put back if the race goes on: yellow or green)
        self.finish_deadline = 0.0
        self.next_at: float | None = None
        self.next_delay_s = NEXT_SESSION_DELAY
        self._clear_vsc()

    @staticmethod
    def _clean_penalty(given: dict) -> dict:
        """The penalty of a VSC / FCY as the judges use it: {kind, laps, warnings, severe_s}. Raises ValueError when something is out of range. Fields a client does not send keep their defaults."""
        if given.get("kind") not in ("none", "pits") or (given["kind"] == "pits" and not 1 <= given.get("laps", 0) <= LAPS_MAX):
            raise ValueError(f"the penalty is none or a drive-through of 1 to {LAPS_MAX} laps")
        warnings, severe = given.get("warnings", WARN_DEFAULT), given.get("severe_s", SEVERE_DEFAULT_S)
        if not WARN_MIN <= warnings <= WARN_MAX:
            raise ValueError(f"the warnings are {WARN_MIN} to {WARN_MAX} sectors in a row")
        if not 0 <= severe <= SEVERE_MAX_S:
            raise ValueError(f"the severe penalty is 0 to {SEVERE_MAX_S} s")
        return {"kind": given["kind"], "laps": given.get("laps", 0) if given["kind"] == "pits" else 0, "warnings": warnings, "severe_s": severe}

    def _clear_vsc(self) -> None:
        self.vsc_start = 0.0
        self.vsc_id, self.grace_end, self.tolerance_kmh, self.vsc_penalty = 0, 0.0, TOL_DEFAULT, {"kind": "none", "laps": 0, "warnings": WARN_DEFAULT, "severe_s": SEVERE_DEFAULT_S}
        self.violations, self.exempt = [], []
        self.vsc_mode, self.vsc_profiles, self.vsc_fallback = "delta", {}, False   # every VSC/FCY is judged by delta (the only mode); vsc_profiles: car model -> minimum ms of the 20 sectors, frozen at the start
        self._since: float | None = None   # the instant (clock of the samples) a delta VSC was deployed: latched ONCE per VSC, never recomputed from the wall clock
        self._pen_cars: set[tuple[int, int]] = set()   # (car, slot generation) already penalised in this flag, by whichever judge: one penalty per car and flag
        self._sev_cars: set[tuple[int, int]] = set()   # (car, slot generation) that already got the severe level in this flag
        self._green_clear_since = self._green_last_look = None
        self._green_anchor = None
        self._green_laps = -1  # first leader crossing is partial
        self._green_warned = self._green_logged = False
        self._green_crossing = None
        self._green_stage = None
        self._green_started = self.clock.monotonic()
        self._green_speeds, self._green_connected = {}, set()
        self._green_due = False
        self._green_go_at = None   # monotonic: the green of this VSC / FCY was announced and comes at this instant if the track is still clear
        self._limits_counted: dict[int, float] = {}  # monotonic; session-owned, at most 256 slots, under _lock
        self._pit_lap: set[int] = set()  # pit observed during the current lap; protected by _lock
        self._pit_seen: dict[int, float] = {}  # car id -> when the hub last said it is in the pit lane
        self._hub_seen: dict[int, float] = {}  # car id -> when its hub last spoke (a pit report or the automatic-flags question): the VSC/FCY judge does not punish a car that never got the flag
        self._visit_start: dict[int, float] = {}   # car id -> when its pit-lane visit of now began (a drive-through is served when the visit ENDS: `_close_visit`)
        self._visit_stopped: set[int] = set()      # cars that stood still at some point of that visit
        self._still_from: dict[int, float] = {}    # car id -> since when it stands still in this visit
        self._still_for: dict[int, float] = {}     # car id -> the longest it stood still in this visit
        self.mpit_stops: dict[str, int] = {}       # who (`_mpit_key`) -> valid mandatory stops made
        self.pit_stops: dict[int, int] = {}        # car id -> pit visits it stood still in (the live board's «Paradas»; counted once, when the visit closes)
        self.pit_last_ms: dict[int, tuple[str, int]] = {}   # car id -> (who was in it, how long its last visit with a stop took in the pit lane: ms, client evidence)
        self.tyre_now: dict[int, str] = {}         # car id -> the compound its hub last said (short name, else the index): the live board's «Neum.»

    def audit(self, kind, **fields):
        session = self.session_ref if isinstance(self.session_ref, dict) else {}
        raceaudit.record(self.server_id, kind, session={k: session.get(k) for k in ("session_type", "name")},
                         rulebook_revision=self.neutralization_rule.get("rulebook_revision") or self.audit_revision or session.get("rulebook_revision"),
                         mode=self.neutralization_rule.get("mode", "off"), guids=self.audit_guids, **fields)

    def _bump(self) -> None:
        state = {"flag": self.flag, "pacecar": self.pace_car_state(), "pace_park": self.pace_park,
                 "caution": self.caution.snapshot() if self.caution else None,
                 "caution_laps": self.caution_laps, "auto_off": sorted(self.auto_off),
                 "penalties": list(self.penalties), "formation": self.formation, "one_more": self.one_more,
                 "auto_yellow": self.auto_yellow, "flag_modes": dict(self.flag_modes),
                 "green_laps": self._green_laps, "green_clear_since": self._green_clear_since}
        if state != self._audit_state:
            self.audit("state_change", previous=self._audit_state, state=state, executed=True)
            self._audit_state = deepcopy(state)
        self.rev += 1
        self.ts = self.clock.time()

    @fieldrec.capture(_lock)
    def set_flag(self, flag: str, pace_kmh: int | None = None, grace_s: int = GRACE_DEFAULT, tolerance_kmh: int = TOL_DEFAULT, penalty: dict | None = None, now: float | None = None, source: str = "director", field=None) -> list[tuple]:
        """Return NASCAR actions for the caller to execute after releasing the lock."""
        if flag not in FLAGS:
            raise ValueError(f"flag must be one of {', '.join(FLAGS)}")
        now = self.clock.time() if now is None else now
        pen = {"kind": "none", "laps": 0}
        if flag in SLOWING:   # validate BEFORE touching the state: a refused VSC leaves everything as it was
            if pace_kmh is None or not PACE_MIN <= pace_kmh <= PACE_MAX:
                raise ValueError(f"a VSC needs a pace between {PACE_MIN} and {PACE_MAX} km/h")
            if not GRACE_MIN <= grace_s <= GRACE_MAX:
                raise ValueError(f"the grace is between {GRACE_MIN} and {GRACE_MAX} s")
            if not 0 <= tolerance_kmh <= TOL_MAX:
                raise ValueError(f"the tolerance is between 0 and {TOL_MAX} km/h")
            pen = self._clean_penalty(penalty or DEFAULT_PENALTY)
        with _lock:
            if flag == "green":
                self.red_ref = None   # (the restart is over: nobody holds the red order any more)
            if self.formation and source != "formation":   # (a director's flag, an incident: the formation is over and its yellow is no caution: what follows is a flag like any other)
                self._end_formation()
                self.flag = "green"
            if self._neutralization_sc and flag not in CAUTION:
                self._sc_cooldown_until = self.clock.monotonic() + SC_INCIDENT_COOLDOWN_S
                self._neutralization_sc = False
            self._neutralization_flag = source == "incident" and flag in SLOWING
            was_caution = self.flag in CAUTION
            pits = {car for car, t in self._pit_seen.items() if now - t < PIT_RECENT}   # (before _clear_vsc forgets them)
            if self.flag == "fcy" and flag == "green":
                self._fcy_green_dues(now)   # (before _clear_vsc: the judges still hold what each car gained over the flag)
            self._clear_vsc()
            self.flag, self.pace_kmh = flag, None
            if flag == "checkered":
                self._mpit_finish(now)
            if flag == "green" and self.pace_out:
                self.pace_park = True   # (also after "to go": it keeps being told to come in once the caution is over)
            self.pace_out = self.pace_out and flag in CAUTION
            if flag == "yellow" and (self.auto_pace or self.nascar is not None) and self.pace_car is not None and source != "formation" and not self.pace_out:   # (the automatic deployment: as the director's button, without its yellow)
                self.pace_out, self.pace_tp, self.pace_park = True, False, False
                self.pace_car_in = self.pace_car_pitted = self.one_more = self.go_armed = False   # (a restart called before it went in is over: it leads again)
            if flag not in CAUTION:
                self.caution = None
                self.notices = [x for x in self.notices if not x.get("hold") or x.get("hold") == "winner"]   # (the caution is over: what was held on the screen goes with it, but the winner stays until the session restarts)
            if flag in SLOWING:
                self.pace_kmh, self.tolerance_kmh, self.vsc_penalty = pace_kmh, tolerance_kmh, pen
                self.vsc_id, self.grace_end, self.vsc_start, self._since = next(_vsc_ids), now + grace_s, now, None   # (the delta runs from the deployment; the grace only holds the punishment back)
                self.vsc_profiles = self.reflaps.profiles(VSC_FACTOR) if flag == "vsc" else {}   # a VSC: the minimum time of every sector from the car's own best clean lap; an FCY has no reference lap: the pace itself is the reference (the default profile below)
                self.vsc_fallback = flag == "vsc" and not bool(self.vsc_profiles)   # a VSC asked for reference laps and there are none yet: its cars are judged by the speed delta until they have one
            actions = self.nascar.on_flag(flag) if self.nascar and source not in ("nascar", "formation") else []
            if field is not None and (self.nascar or self.pace_car is not None or self.caution):   # (without NASCAR only behind a pace car: a plain yellow with nobody to lead is just a flag)
                samples = field.samples() if hasattr(field, "samples") and callable(field.samples) else None
                if isinstance(samples, dict):
                    snap = {c: getattr(s, "progress", s) for c, s in samples.items()}
                    laps = {c: s.completed_laps for c, s in samples.items() if getattr(s, "completed_laps", None) is not None}
                else:
                    snap = field.snapshot() if hasattr(field, "snapshot") else dict(field)
                    raw_laps = getattr(field, "completed_laps", None)
                    laps = dict(raw_laps) if isinstance(raw_laps, dict) else None
                actions += self._caution_step(flag, was_caution, snap, now, pits, laps)
            self._bump()
            self.audit("flag", flag=flag, source=source, pace_kmh=pace_kmh, grace_s=grace_s, tolerance_kmh=tolerance_kmh, penalty=pen, actions=actions,
                       thresholds=raceaudit.thresholds(pace_rules, delta_rules, pass_rules, caution_rules), executed=True)
            log.info("flag %s source=%s was_caution=%s actions=%s", flag, source, was_caution, actions)
            return actions

    def without_pace_car(self, progress: dict) -> dict:
        """The pace car is not a competitor: out of the order, the free pass, the passing judgement and the restart."""
        return {c: v for c, v in progress.items() if c != self.pace_car} if self.pace_car is not None else progress

    def pace_car_state(self) -> dict | None:
        """What the pace car's own hub reads: wait in the pits / lead the field / come in."""
        if self.pace_car is None:
            return None
        if self.pace_tp:
            mode = "tp"
        else:   # only the director deploys it (pace_deploy) or a rolling start; green returns it even without "to go"; a "to go" in a caution it never came out for leaves it waiting
            mode = "in" if self.pace_park or (self.pace_car_in and self.pace_out) else ("lead" if self.pace_out else "wait")
        out = {"car": self.pace_car, "kmh": self.pace_live or self.pace_car_kmh, "mode": mode}
        ref = self.session_ref if isinstance(self.session_ref, dict) else {}
        box = _pace_box(ref.get("track"), ref.get("track_config"), self.pace_car)
        if box:
            out["box"] = box   # where its own pit box is on the ground [x, z]: the hub parks it when it gets there (by place, not by time)
        return out

    def start_hold_view(self) -> dict | None:
        """The orderly start for the hubs: {id, row, step_ms}: the rows 0..row may go (a row = two cars of the grid, P1 and P2 are row 0 and are never held); the rest keep their brake. Relative on purpose (no clock of
        ours reaches the hub: the website caches the state a second or two): the hub only compares its own row with `row`. None = nobody is held (not armed, or over: it ends START_HOLD_MAX_S after the first car moved,
        or START_HOLD_ARMED_MAX_S after it was armed if nobody ever did)."""
        with _lock:
            if self._hold_armed is None:
                return None
            mono = self.clock.monotonic()
            go = self._hold_go
            wait = self.session_ref.get("wait_time") if isinstance(self.session_ref, dict) else None
            if isinstance(wait, (int, float)) and wait >= 0:   # (the countdown is over: the rows count from the lights, moved or not; a first mover seen LATER than that never moves them back)
                lights = self._hold_armed + wait + START_HOLD_LIGHTS_MARGIN_S
                if mono >= lights and (go is None or lights < go):
                    go = lights
            if go is None:
                return None if mono - self._hold_armed > START_HOLD_ARMED_MAX_S else {"id": self._hold_id, "row": 0, "step_ms": int(self._hold_step * 1000)}
            gone = mono - go
            if gone > START_HOLD_MAX_S:
                return None
            return {"id": self._hold_id, "row": max(0, int(gone // self._hold_step)), "step_ms": int(self._hold_step * 1000)}

    def _end_formation(self, keep_hold: bool = False) -> None:
        self.formation = False
        self._f1 = None
        if not keep_hold:   # (the orderly start of a NASCAR rolling start is part of the formation; the F1 one goes on after the green, row by row)
            self._hold_armed = self._hold_go = None
        self.lap_base = self.leader_laps_seen   # (the laps of the formation are not race laps)

    @fieldrec.capture(_lock)
    def start_formation(self) -> bool:
        """The race begins: a rolling start behind the pace car. Only with a pace car and nothing run yet (a NASCAR race: its engine at lap 0; any other race asks for it with `rolling`); otherwise the standing start goes on as always."""
        with _lock:
            f1 = FORMATION_MODE.get(self.server_id) == "f1"
            if not ((self.pace_car is not None or f1) and self.flag == "green" and (self.nascar is None or self.nascar.laps == 0) and not self.formation):   # (an F1 start needs no pace car: the pole sitter leads)
                return False
            self.formation, self._formation_moving = True, False
            self._f1 = {"phase": "lap", "t": self.clock.monotonic(), "still": {}, "warned": False, "go_at": None} if f1 else None
            self.pace_live = None
            step = START_HOLD_STEP_S.get(self.server_id, 0.0)
            if step > 0 and not f1:   # (arm the orderly start: the hubs hold every car but the first row until the rows are called)
                self._hold_id, self._hold_step, self._hold_armed, self._hold_go = self._hold_id + 1, step, self.clock.monotonic(), None
                self.audit("start_hold_armed", id=self._hold_id, step_s=step, executed=True)
            self.caution_laps, self.pace_car_in, self.pace_car_pitted, self.one_more = -1, False, False, False
            self.form_crossed = None
            self.pace_tp = False
            self.set_flag("yellow", source="formation")   # (no field: no Caution, no free pass, no order, nobody is judged for passing)
            self.pace_out, self.pace_park = True, False   # (the rolling start is the one yellow that brings the pace car out by itself)
            return True

    @fieldrec.capture(_lock)
    def formation_lap(self, car: int) -> bool:
        """A car crossed the line in the formation: the first crossing (the pace car's from the grid, or a competitor's when the pace car never got there: it started behind, spun, was held) brings the 'one to go' -> True:
        the pace car goes in at the end of the formation lap that follows, before the line, and the green comes at the next crossing. It cannot depend on the pace car alone: a pace car that never crosses would hold the race."""
        with _lock:
            if not self.formation or self.pace_car_in or self._f1 is not None:   # (the F1 start follows the leader's progress, not a crossing: the cars stop BEHIND the line)
                return False
            if self.clock.time() - self._pit_seen.get(car, -1e9) < PIT_CLEAR:
                return False
            self.caution_laps += 1
            self.audit("formation_lap", car=car, pace_car=car == self.pace_car, laps=self.caution_laps, executed=True)
            if self.caution_laps < FORMATION_LAPS:
                return False
            self.pace_car_in, self.pace_car_pitted = True, False
            self.form_crossed = {car}
            self._bump()
            return True

    @fieldrec.capture(_lock)
    def pace_to_pits(self) -> bool:
        """The director sends the pace car to the pits (it spun, it drives oddly, the formation lap is over and nobody crossed). In the formation: the same 'one to go' the first crossing brings (the green follows when it is in the pits
        and a competitor crosses). Out leading a caution: it only goes back, with no restart armed (`pace_park`: the 'to go' stays the director's). False when it is not out. Idempotent."""
        with _lock:
            if self.pace_car is None:
                return False
            if self.formation:
                if not self.pace_car_in:
                    self.pace_car_in, self.pace_car_pitted = True, False
            elif self.pace_out and not (self.pace_car_in or self.pace_park):
                self.pace_park = True
            else:
                return self.pace_car_in or self.pace_park   # (already on its way in: nothing to do; not out: nothing to send)
            self.audit("pace_to_pits", car=self.pace_car, formation=self.formation, executed=True)
            self._bump()
            return True

    def set_zones(self, key: tuple, zones: list[dict]) -> None:
        """The zones read for (track, layout) (outside the lock: app/racecontrol.py refresh_zones). Another track than the one the flags were put on clears them."""
        with _lock:
            session = self.session_ref if isinstance(self.session_ref, dict) else {}
            if key != (str(session.get("track") or ""), str(session.get("track_config") or "")):
                return   # (a read that began for a track this session is no longer on: an older one finishing late)
            if key == self.zones_key and zones == self.zones:
                return
            if key != self.zones_key or len(zones) != len(self.zones):
                self.sector_flags = {}
            self.zones, self.zones_key = zones, key
            self._bump()

    def set_sector_flag(self, zone: int | None, kind: str | None) -> None:
        """The director's sector flag: `kind` "yellow" / "double" on zone `zone`, None takes it off; zone and kind None = every sector flag off. ValueError when the zone does not exist."""
        with _lock:
            if zone is None:
                if kind is not None:
                    raise ValueError("a flag needs a zone")
                self.sector_flags = {}
            elif not 0 <= zone < len(self.zones):
                raise ValueError(f"no zone {zone} on this track ({len(self.zones)} zones)")
            elif kind is None:
                self.sector_flags.pop(zone, None)
            else:
                self.sector_flags[zone] = kind
            self.audit("sector_flag", zone=zone, flag=kind, name=self.zones[zone]["name"] if zone is not None else None, executed=True)
            self._bump()

    def _pace_leads(self) -> bool:
        """The pace car is out leading (not merely named and waiting in the pits): only then do its laps, its pace and its pit report run the caution."""
        return self.pace_car is not None and self.pace_out and not self.pace_park   # (sent back to the pits: parked, its crossings no longer count)

    @fieldrec.capture(_lock)
    def pace_deploy(self, field=None) -> list[tuple] | None:
        """The director deploys the pace car: it leaves the pits and leads. Under green it puts the yellow out first, and a VSC / FCY out becomes that yellow (its actions are returned for the caller, as set_flag's). A deployment after "to go" cancels that
        restart (the pace car is out again). None = no pace car on the server."""
        with _lock:
            if self.pace_car is None:
                return None
            actions = [] if self.flag == "yellow" else self.set_flag("yellow", field=field)   # (under green it puts the yellow out; a VSC / FCY ends: the pace car leads the field, nobody keeps a delta of their own)
            self.pace_out, self.pace_tp = True, False
            self.pace_park = self.pace_car_in = self.pace_car_pitted = self.one_more = self.go_armed = False
            self.go_early = self.blocked_crossings = 0
            self.audit("pace_deploy", car=self.pace_car, flag=self.flag, executed=True)
            self._bump()
            return actions

    @fieldrec.capture(_lock)
    def pace_teleport(self) -> bool:
        """Panic: the pace car goes to its box NOW (teleported by its hub; the bot jumps there) and parks. It no longer leads: the green does not wait for it to report the pit lane. False = no pace car on the server."""
        with _lock:
            if self.pace_car is None:
                return False
            self.pace_to_pits()   # (the formation's "one to go" if one runs)
            self.pace_tp, self.pace_out, self.pace_park, self.pace_car_pitted = True, False, False, True
            self.audit("pace_teleport", car=self.pace_car, executed=True)
            self._bump()
            return True

    @fieldrec.capture(_lock)
    def pace_watch(self, samples: dict, speeds: dict[int, float], mono: float) -> str | None:
        """The safety net of the pace car, whoever drives it (a real client or the bot): leading a caution and stuck (< PACE_STUCK_KMH for PACE_STUCK_S) or silent (no fresh update for PACE_SILENT_S) it is sent to the pits
        by itself (`pace_to_pits`: no restart armed, the 'to go' stays the director's). -> "stuck" / "silent" the moment it does that, so the adapter can say it; else None. A green is never put automatically."""
        with _lock:
            if self.pace_car is None or not self.pace_out or self.pace_car_in or self.pace_park:
                self._pace_bad = self._pace_moved = None
                return None
            v = speeds.get(self.pace_car)   # (the adapter only gives the fresh ones)
            if v is not None and v >= PACE_STUCK_KMH:
                self._pace_moved = self.pace_car
            kind = "silent" if v is None else ("stuck" if v < PACE_STUCK_KMH else None)
            if kind is None:
                self._pace_bad = None
                return None
            if not self._pace_bad or self._pace_bad[:2] != (kind, self.pace_car):
                self._pace_bad = (kind, self.pace_car, mono)
                return None
            if mono - self._pace_bad[2] < (PACE_SILENT_S if kind == "silent" else (PACE_STUCK_S if self._pace_moved == self.pace_car else PACE_LEAVE_S)):
                return None
            self._pace_bad = None
            self.audit("pace_auto_park", car=self.pace_car, fault=kind, kmh=v, executed=True)
            return kind if self.pace_to_pits() else None

    @fieldrec.capture(_lock)
    def formation_tick(self, samples: dict, speeds: dict[int, float]) -> list[tuple]:
        """The F1 rolling start, one look (every monitor tick): LAP the field follows the pace car round; when the leader has driven `F1_LEAD_DONE` of the lap the pace car is told to come in (it pits before the line)
        -> REGROUP every car goes back to its slot just behind the line and stands (under F1_STILL_KMH for F1_STILL_S), the pace car in the pits -> COUNT F1_GO_DELAY_S -> the green (`formation_go`).
        Never an automatic green on a field that did not form: past F1_REGROUP_MAX_S the director is told once and the green is theirs. A NASCAR start (`_f1` None) is not touched. -> [("regroup",) | ("late",) | ("green",)]: the adapter says them (the texts are its own)."""
        with _lock:
            f = self._f1
            if f is None or not self.formation:
                return []
            now_m = self.clock.monotonic()
            field = {c: s for c, s in samples.items() if c != self.pace_car}
            if f["phase"] == "lap":
                lead = max((s.progress for s in field.values()), default=None)
                if lead is not None and lead >= F1_LEAD_DONE:
                    self.pace_car_in, self.pace_car_pitted = True, False
                    f["phase"], f["t"] = "regroup", now_m
                    self.audit("f1_regroup", lead=lead, executed=True)
                    self._bump()
                    return [("regroup",)]
                return []
            if f["phase"] == "regroup":
                t = self.clock.time()
                in_pit = {c for c, seen in self._pit_seen.items() if t - seen < PIT_CLEAR}
                present = [c for c in field if c not in in_pit]
                for c in present:
                    v, p = speeds.get(c), field[c].progress
                    on_grid = self.grid_near.get(c) if self.grid_restart and c in self.grid_near else (p % 1.0 >= F1_GRID_FROM or p % 1.0 < 1.0 - F1_GRID_FROM)   # (the grid can be behind the line or past it)
                    if v is not None and v < F1_STILL_KMH and p >= F1_LAP_MIN and on_grid:
                        f["still"].setdefault(c, now_m)
                    else:
                        f["still"].pop(c, None)
                for c in [c for c in f["still"] if c not in present]:   # (a car that left or is in the pits starts its stand again when it is back: never "formed" by an old time)
                    f["still"].pop(c)
                formed_cars = [c for c in present if c in f["still"] and now_m - f["still"][c] >= F1_STILL_S]
                formed = bool(present) and len(formed_cars) == len(present)   # (never "formed" by an empty field)
                late = now_m - f["t"] > F1_REGROUP_MAX_S   # (the start is automatic: past this it goes on without the cars that are not in place, and a pace car that never came in does not hold it)
                ready = formed and (self.pace_car_pitted or self.pace_car is None)
                if ready or late:
                    if self.grid_restart:   # (the grid boxes are known: the real start is acServer's own, by restarting the session; who is not in place starts from the pits)
                        f["phase"] = "restart"
                        pit_start = [c for c in present if c not in formed_cars] + [c for c in field if c in in_pit]
                        self.audit("f1_formed", cars=len(formed_cars), restart=True, late=late, pit_start=pit_start, executed=True)
                        return [("restart", formed_cars, pit_start)]
                    f["phase"], f["go_at"] = "count", now_m + F1_GO_DELAY_S
                    step = START_HOLD_STEP_S.get(self.server_id, 0.0)
                    if step > 0:   # (the standing start goes out row by row: the rows count from the green, which is `go_at`)
                        self._hold_id, self._hold_step, self._hold_armed, self._hold_go = self._hold_id + 1, step, now_m, f["go_at"]
                        self.audit("start_hold_armed", id=self._hold_id, step_s=step, executed=True)
                    if not ready:   # (the time ran out: a car not in place, or the pace car still out)
                        self.audit("f1_regroup_late", waiting=[c for c in present if c not in formed_cars], pace_in_pits=self.pace_car_pitted, executed=True)
                        return [("late",)]
                    self.audit("f1_formed", cars=len(present), executed=True)
                    return []
                return []
            if f["phase"] == "count" and now_m >= f["go_at"]:
                return [("green",)]
            return []

    def f1_phase(self) -> str | None:
        """The phase of an F1 formation (lap | regroup | count | restart), None outside one."""
        with _lock:
            return self._f1["phase"] if self.formation and self._f1 else None

    @fieldrec.capture(_lock)
    def grid_restart_done(self) -> bool:
        """The F1 field is formed in its boxes and the adapter restarted the session: the formation is over here (the restarted session has a state of its own). False when it is not that moment."""
        with _lock:
            f = self._f1
            if not (self.formation and f and f["phase"] == "restart"):
                return False
            self._end_formation()
            self.grid_held, self.grid_near = set(), {}
            return True

    @fieldrec.capture(_lock)
    def grid_box_due(self, car: int, metres: float) -> bool:
        """`car` stood `metres` from its own grid box when the field formed: a `FlagDue` of kind `grid` (GRID_BOX_PENALTY_S on the race result, app/stewards/auto.py flag_penalties). It lives in the module's
        pending ledger, not in this state: the RESTART_SESSION that follows makes a new state, the ledger is kept. True when it was written down."""
        with _lock:
            guid = str(self.audit_guids.get(car) or "")
            if not guid or len(_flag_dues_pending) >= MAX_FLAG_DUES_PENDING:
                log.warning("grid box: car %s out of position by %.1f m but it cannot be written down (no driver or ledger full)", car, metres)
                return False
            n = self.flag_count[(guid, "grid")] = self.flag_count.get((guid, "grid"), 0) + 1
            key = (self.server_id, self.cuts_session_key, guid, "grid", n)
            _flag_dues_pending[key] = dict(server_id=self.server_id, session_key=self.cuts_session_key, driver_guid=guid, kind="grid", seq=n, seconds=GRID_BOX_PENALTY_S, ts=time.time())
            self.audit("grid_box_due", car=car, metres=round(metres, 2), seconds=GRID_BOX_PENALTY_S, executed=True)
            return True

    @fieldrec.capture(_lock)
    def formation_go(self) -> bool:
        """The F1 start is formed and the count is over: the formation ends with the green (the hold of the rows, if on, keeps going after it). False when it is not that moment (the director's own green came first)."""
        with _lock:
            f = self._f1
            if not (self.formation and f and f["phase"] == "count" and self.clock.monotonic() >= f["go_at"]):
                return False
            self._end_formation(keep_hold=True)
            self.set_flag("green", source="formation")
            return True

    @fieldrec.capture(_lock)
    def pace_adapt(self, samples: dict, metres: float | None) -> None:
        """The adaptive pace (`PACE_ADAPT`): while the pace car leads, its speed follows the gap to the car right behind it (`adaptive_pace`); the hub already ramps to whatever `pacecar.kmh` says."""
        with _lock:
            pc = samples.get(self.pace_car) if self.pace_car is not None else None
            if (self.server_id not in PACE_ADAPT or pc is None or not metres or self.pace_car_in or self.pace_park
                    or not (self.pace_out or self.formation)):
                if self.pace_live is not None:
                    self.pace_live = None
                    self._bump()
                return
            behind = [((pc.progress - s.progress) % 1.0) * metres for c, s in samples.items() if c != self.pace_car]
            new = adaptive_pace(self.pace_car_kmh, min(behind, default=None), self.pace_live)
            if new != self.pace_live:
                self.pace_live = new
                self._bump()

    @fieldrec.capture(_lock)
    def formation_green(self, car: int, alone: bool) -> bool:
        """After the 'one to go' of the formation: the green when the pace car is in the pit lane and a competitor crosses the line (alone on the track: when the pace car arrives)."""
        with _lock:
            if not (self.formation and self.pace_car_in) or self._f1 is not None:   # (an F1 start has no green at the line: the field stops on the grid and its green is `formation_go` / the restart)
                return False
            if (car == self.pace_car) != alone:
                return False
            if not alone and self.clock.time() - self._pit_seen.get(car, -1e9) < PIT_CLEAR:
                return False
            if not alone and self.form_crossed is not None and car not in self.form_crossed:
                self.form_crossed.add(car)
                return False   # (its crossing of the lap the formation ended in: not a blocked green, the green is a lap later)
            if not self.pace_car_pitted:
                if not alone:
                    self.blocked_crossings += 1   # (a competitor crossed and the pace car is not in the pits: after two the director is told)
                return False
            self._end_formation()
            self.set_flag("green", source="formation")
            return True

    @fieldrec.capture(_lock)
    def green_if_due(self, car: int, field=None) -> list[tuple] | None:
        """"To go" was called under our caution: the green comes out by itself (None = not due) once the pace car is in the pit lane (its hub said so) and the car that takes the restart crosses the line
        (the first of the restart order; with nobody to restart, the pace car reporting from the pits). Without a pace car, the restart leader crossing is enough. Checked and set under one lock:
        a director's checkered or a new pace car cannot slip in between."""
        with _lock:
            if self._neutralization_sc and ("neutralization" in self.auto_off or self.neutralization_rule.get("mode") != "live"):
                return None
            if self.flag in SLOWING and not self.pace_out:
                return None   # (the green of a VSC / FCY is timed: neutralization_clear_tick / take_green)
            if not (self.pace_car_in and self.flag in CAUTION and self.caution):
                return None
            if car != (self.caution.restart[0] if self.caution.restart else (self.pace_car if self._pace_leads() else None)):
                return None
            if car != self.pace_car and self.clock.time() - self._pit_seen.get(car, -1e9) < PIT_CLEAR:
                return None   # A lap through the pit lane cannot start a restart.
            if not self.go_armed:
                self.go_early += 1
                if self.go_early == 1:   # (a second crossing is a whole lap later: the progress never showed the car mid-lap, so the green goes ahead)
                    self.audit("green_held", car=car, reason="partial_lap", executed=False)
                    log.info("green held: car %s crossed before a whole lap since the \"to go\"", car)
                    return None
                self.audit("green_crossing_fallback", car=car, crossings=self.go_early, executed=False)
                log.info("green: car %s crossed twice since the \"to go\" without being seen mid-lap", car)
            if self._pace_leads() and not self.pace_car_pitted:
                if self.caution.restart:
                    self.blocked_crossings += 1
                self.audit("green_held", car=car, pace_car=self.pace_car, reason="pace_not_pitted", blocked=self.blocked_crossings, executed=False)
                log.info("green held: restart leader %s crossed but the pace car %s has not reported the pit lane (blocked=%s)", car, self.pace_car, self.blocked_crossings)
                return None
            return self.set_flag("green", field=field)

    def track_clear(self, speeds, pit_seen, now, *, pace_car=None, fresh=None, strict=False, connected=None):
        """NASCAR's unchanged stopped/contact test; strict callers also require telemetry.

        fresh is the set whose speed AND position are recent. connected must come
        from the connection roster, not the subset that already has telemetry.
        """
        pits = {c for c, t in pit_seen.items() if now - t < (PIT_EXEMPT_FOR if strict else PIT_CLEAR)}
        stopped = [c for c, v in speeds.items() if c != pace_car and v < STANDING and c not in pits]
        involved = self.watch.recent_involved(now, INVOLVED_FOR)
        missing = []
        if strict:
            missing = sorted(c for c in (connected if connected is not None else speeds)
                             if c != pace_car and c not in pits
                             and (fresh is None or c not in fresh or c not in speeds
                                  or not math.isfinite(speeds[c])))
        return TrackClear(stopped, involved, missing)

    def _green_track(self, samples, speeds, connected, mono, now):
        cars = {c for c in set(connected) - self.neutralization_excluded - {self.pace_car} if self.on_track(c, samples.get(c))}   # (only who was racing: a car in the garage, on the grid or still loading never blocks the green; one that raced and went silent still does: its sample stays, stale)
        cars -= self.boxed
        fresh = {c for c, sample in samples.items()
                 if 0 <= mono - sample.stamp <= self.neutralization_rule["stale_telemetry_s"]}
        status = self.track_clear({c: v for c, v in speeds.items() if c in cars}, self._pit_seen, now,
                                  pace_car=self.pace_car, fresh=fresh, strict=True, connected=cars)
        track = cars - {c for c, t in self._pit_seen.items() if now - t < PIT_EXEMPT_FOR}
        stopped, slow = list(status.stopped), []
        for c in track & fresh & speeds.keys():
            v = speeds[c]
            others = [speeds[k] for k in track & fresh & speeds.keys() if k != c
                      and math.isfinite(speeds[k]) and speeds[k] >= MOVING_KMH]
            pace = statistics.median(others) if others else 0
            if not math.isfinite(v):
                continue
            if v <= STOP_KMH:
                if c not in stopped:
                    stopped.append(c)
            elif pace and v < pace * self.neutralization_rule["slow_car"]["pace_ratio"]:
                slow.append(c)
        return status._replace(stopped=stopped, slow=tuple(sorted(slow)))

    def _green_notice(self, verdict, now):
        mode = self.neutralization_rule.get("mode")
        texts = {
            "two": "DOS PARA VERDE / TWO TO GREEN",
            "one": "UNA PARA VERDE / ONE TO GREEN",
            "warn": "Máximo de vueltas o tiempo: verde manual / Lap or time limit: director controls green",
        }
        text = f"{self.flag.upper()}: {texts[verdict]}"
        self.audit("auto_green_notice", verdict=verdict, text=text, laps=self._green_laps, executed=mode == "live")
        if mode == "live":
            if verdict == "warn":
                self.drop_hold("togo")
            self.notify(text, "flag", hold="togo" if verdict != "warn" else None)
        else:
            self.autoflags.log.append({"op": verdict, "decision": verdict, "mode": mode,
                                      "timestamp": now, "text": text})

    def _green_handoff(self, now, reason):
        if not self._green_warned:
            self._green_warned = True
            self.audit("auto_green_extension", laps=self._green_laps, reason=reason,
                       director_notified=self.neutralization_rule.get("mode") == "live",
                       executed=self.neutralization_rule.get("mode") == "live")
            self._green_notice("warn", now)

    @fieldrec.capture(_lock)
    def neutralization_clear_tick(self, samples, speeds, mono, now, connected=None):
        """Monitor-owned freshness/clear interval; no I/O, shared with the lap callback under _lock.

        Any stopped/slow evidence interrupts the clear interval immediately (without
        waiting for incident escalation). Missing telemetry never means a clear track.
        """
        with _lock:
            rule = self.neutralization_rule
            active = (rule.get("mode", "off") != "off" and "neutralization" not in self.auto_off
                      and self.flag in SLOWING and self._neutralization_flag and not self.pace_out   # (only the VSC / FCY the judges brought out: one the director put out -- debris, a reason no judge sees -- is the director's to end; 2026-11-29 staging run)
                      and not self.formation and (self.session_ref or {}).get("session_type") == RACE_TYPE)
            if not active:
                self._green_clear_since = self._green_last_look = None
                self._green_go_at, self._green_due = None, False   # (a kill switch, a formation or another flag in between: an announced green is not reused)
                return
            self._green_speeds = dict(speeds)
            self._green_connected = set(connected) if connected is not None else set(samples) | set(speeds)
            if self._green_logged:
                return
            if mono - self._green_started >= rule.get("green_max_wait_s", 600):
                self._green_handoff(now, "time_limit")
            age = rule["stale_telemetry_s"]
            cars = {c: s for c, s in samples.items() if c != self.pace_car and c not in self.neutralization_excluded}
            pits = {c for c, t in self._pit_seen.items() if now - t < PIT_EXEMPT_FOR}
            leader = max(cars, key=lambda c: cars[c].progress) if cars else None
            if (leader is None or leader in pits or cars[leader].progress < 1
                    or not 0 <= mono - cars[leader].stamp <= age):
                self._green_anchor = None
            track = set(cars) - pits
            status = self._green_track(samples, speeds, self._green_connected, mono, now)
            stopped, slow = status.stopped, list(status.slow)
            clear = bool(track) and status.clear
            previous_clear = self._green_clear_since
            if self._green_last_look is None or mono - self._green_last_look > age:
                self._green_clear_since = None
            self._green_last_look = mono
            if self.flag in SLOWING and mono - self._audit_last_status >= 5:
                self.audit("auto_green_status", flag=self.flag, pacecar=self.pace_car_state(), leader=leader, laps=self._green_laps, clear=clear,
                           clear_since=self._green_clear_since, speeds=speeds, stopped=stopped, slow=slow, rule=rule, executed=False)
                self._audit_last_status = mono
            self._green_clear_since = (mono if self._green_clear_since is None else self._green_clear_since) if clear else None
            if previous_clear != self._green_clear_since:
                self.audit("auto_green_timer", previous=previous_clear, clear_since=self._green_clear_since,
                           clear=clear, speeds=speeds, rule=rule, executed=False)
            if self._green_warned:   # (the green is the director's now: an announced one is not shown)
                self._green_go_at, self._green_due = None, False
                return
            due = self._green_clear_since is not None and mono - self._green_clear_since >= rule.get("green_clear_s", 10)
            if due and self._green_go_at is None:   # the track has been clear long enough: announce the green
                self._green_go_at = mono + rule.get("green_countdown_s", 5)
                self.audit("auto_green_notice", verdict="ending", in_s=rule.get("green_countdown_s", 5), executed=rule.get("mode") == "live")
                if rule.get("mode") == "live":
                    self.notify(f"{self.flag.upper()} TERMINA: verde en {round(rule.get('green_countdown_s', 5))} s", "flag", hold="togo")   # (the site translates it for the banners: OPR WP banner_i18n.py)
                else:
                    self.autoflags.log.append({"op": "ending", "decision": "ending", "mode": rule.get("mode"), "timestamp": now})
            if not clear:
                self._green_due = False   # (a green decided by another look is never shown over a track that is not clear now)
            if not clear and self._green_go_at is not None:   # something stopped again during the countdown: no green
                self._green_go_at = None
                self.drop_hold("togo")
                self.audit("green_held", reason="track_not_clear", stopped=stopped, slow=slow, executed=False)
            elif due and mono >= self._green_go_at:
                if rule.get("mode") == "live":
                    self._green_due = True
                elif not self._green_logged:   # shadow: what it would have done, once (the calibration replays count it)
                    self._green_logged = True
                    self.audit("auto_green_decision", clear=True, executed=False)
                    self.autoflags.log.append({"op": "green", "decision": "green", "mode": rule.get("mode"), "timestamp": now, "text": "habría vuelto a verde"})

    @fieldrec.capture(_lock)
    def take_green(self, field=None) -> bool:
        """The timed green of a VSC / FCY is due (neutralization_clear_tick announced it and the track stayed clear): show it. -> True when it was shown."""
        with _lock:
            rule = self.neutralization_rule
            fresh = self._green_last_look is not None and 0 <= self.clock.monotonic() - self._green_last_look <= rule.get("stale_telemetry_s", 1.5)   # (decided on a look that is still current)
            due, self._green_due = self._green_due and fresh and not self._green_warned and self._green_go_at is not None and self._green_clear_since is not None, False
            if not due or self.flag not in SLOWING or self.pace_out or rule.get("mode") != "live" or "neutralization" in self.auto_off:
                return False
            self.audit("auto_green_decision", clear=True, executed=True)
            self.set_flag("green", source="neutralization", field=field)
            return True

    def _caution_ready(self, samples, speeds, connected, now: float) -> list[str]:
        """Why the caution is not ready for the next step of the restart (empty = ready): a car stopped or just involved, a car with no fresh telemetry, a car driving the pit lane (it rejoins
        at the tail: wait for it), a running car not yet lined up behind the pace car. Without samples (a caller that has none) only the stopped/involved test of track_clear."""
        if samples is None:
            st = self.track_clear(speeds, self._pit_seen, now, pace_car=self.pace_car)
            return (["stopped"] if st.stopped else []) + (["involved"] if st.involved else [])
        mono = time.monotonic()
        racing = {c for c in connected if c != self.pace_car and c not in self.boxed and self.on_track(c, samples.get(c))}   # (a car in the garage, on the grid or still loading never blocks)
        fresh = {c for c, smp in samples.items() if 0 <= mono - smp.stamp <= self.neutralization_rule.get("stale_telemetry_s", 1.5)}
        st = self.track_clear({c: v for c, v in speeds.items() if c in racing}, self._pit_seen, now, pace_car=self.pace_car, fresh=fresh, strict=True, connected=racing)
        why = (["stopped"] if st.stopped else []) + (["involved"] if st.involved else []) + (["stale"] if st.missing else [])
        if any(now - t < PIT_CLEAR and speeds.get(c, 0.0) > STANDING for c, t in self._pit_seen.items() if c != self.pace_car and c in connected):
            why.append("pit_lane")
        ref = self.pace_car if self.pace_car is not None and self._pace_leads() else (self.caution.leader if self.caution else None)   # (no pace car leading: the field lines up behind the leader)
        pace = samples.get(ref) if ref is not None else None
        if pace is not None:
            pit = {c for c, t in self._pit_seen.items() if now - t < PIT_CLEAR}
            cars = [c for c in racing if c not in pit and c != ref]
            frac = max(BUNCH_MIN_FRAC, BUNCH_M_PER_CAR * len(cars) / self.track_len) if self.track_len else 0.3
            if any((pace.progress - samples[c].progress) % 1.0 > frac for c in cars):
                why.append("not_lined_up")
        return why

    def _pits_open_lap(self) -> int:
        """The caution lap after which the pit lane opens by itself: the server's `caution` rule, PITS_OPEN_LAP when it has none."""
        return (self.neutralization_rule.get("caution") or {}).get("pits_open_lap", PITS_OPEN_LAP)

    def _caution_laps_range(self) -> tuple[int, int]:
        """(earliest, latest) laps of the automatic 'to go': the server's `caution` rule (Reglas del servidor), the module defaults when the rule has none."""
        c = self.neutralization_rule.get("caution") or {}
        return c.get("min_laps", CAUTION_MIN_LAPS), c.get("max_laps", CAUTION_MAX_LAPS)

    @fieldrec.capture(_lock)
    def caution_lap(self, car: int, speeds: dict[int, float], now: float, connected: set[int] | None = None, samples=None) -> str | None:
        """A car crossed the line under our caution. Only the pace car's laps count (the leader's when there is no pace car); the first crossing is a part of a lap. -> 'pits' (the first full lap is done: the pit lane opens), 'go' (at least CAUTION_MIN_LAPS
        done and the track is clear: the automatic 'to go', announced as 'two' a lap before: 'two' = "two to go"), 'warn' (CAUTION_MAX_LAPS done and still not clear: said once, from then on the 'to go' is the director's), or None."""
        with _lock:
            c = self.caution
            if self._neutralization_sc and ("neutralization" in self.auto_off or self.neutralization_rule.get("mode") != "live"):
                return None
            if not (c and self.flag in CAUTION and not self.pace_car_in and (self.one_more or not self.caution_notified)):   # (after the six-lap warning only a pending "two to go" still counts)
                return None
            if now - self._pit_seen.get(car, -1e9) < PIT_CLEAR:
                return None   # A pit-lane crossing is not a caution lap on track.
            if self._pace_leads():   # ponytail: deployed mid-caution, the count goes on from the pace car's next crossing (its pit-exit crossing is skipped by PIT_CLEAR)
                if car != self.pace_car:
                    return None
            elif car != c.leader and (connected is None or c.leader in connected):
                return None   # (the leader left the server: any car crossing counts, or the count would never move)
            if self.one_more:   # "two to go" was called: this crossing is the "one to go" -- if the field is ready (the judge of "ready": nobody stopped, in the pit lane, or still catching the line)
                why = self._caution_ready(samples, speeds, connected if connected is not None else set(speeds), now)
                self.audit("caution_ready", step="one", laps=self.caution_laps, why=why, executed=not why)
                if why:
                    self.caution_laps += 1
                    if self.caution_laps >= self._caution_laps_range()[1]:
                        self.one_more, self.caution_notified = False, True
                        return "warn"
                    return None   # (still "two to go": the "one to go" comes at a later crossing)
                self.one_more = False
                self.pace_car_in, self.pace_car_pitted, self.blocked_crossings, self.go_armed, self.go_early = True, False, 0, False, 0
                self._bump()
                log.info("two to go became one to go at the crossing of car %s", car)
                return "one"
            self.caution_laps += 1
            self.audit("caution_lap", car=car, laps=self.caution_laps, speeds=speeds, executed=True)
            opened = self.caution_laps >= self._pits_open_lap() and not c.pits_open   # (>=: a lap that jumps cannot leave the pit lane closed)
            if opened:
                c.open_pits()
                self._bump()
                log.info("caution lap %s counted (car %s): the pit lane opens", self.caution_laps, car)
            if self.caution_laps < self._caution_laps_range()[0] - 1:
                return "pits" if opened else None
                log.info("caution lap %s/%s counted (car %s): too early for the automatic to go", self.caution_laps, self._caution_laps_range()[0], car)
                return None
            status = self.track_clear(speeds, self._pit_seen, now, pace_car=self.pace_car)
            stopped, involved = status.stopped, status.involved
            self.audit("caution_clear", laps=self.caution_laps, stopped=stopped, involved=sorted(involved), min_laps=self._caution_laps_range()[0], max_laps=self._caution_laps_range()[1], executed=False)
            log.info("caution lap %s counted (car %s): stopped=%s recent_involved=%s", self.caution_laps, car, stopped, bool(involved))
            if not stopped and not involved:
                v = "two" if self.caution_laps == self._caution_laps_range()[0] - 1 else "go"
                if v == "go" and (why := self._caution_ready(samples, speeds, connected if connected is not None else set(speeds), now)):   # (a "go" is the "one to go" itself: the same judge of "ready")
                    self.audit("caution_ready", step="go", laps=self.caution_laps, why=why, executed=False)
                    if self.caution_laps >= self._caution_laps_range()[1]:
                        self.caution_notified = True
                        return "warn"
                    return "pits" if opened else None
                return "pits+two" if opened and v == "two" else v   # ("two to go" a lap before: at the next crossing it becomes the "one to go"; with the track not clear then, it waits for the "go" of a later lap)
            if self.caution_laps >= self._caution_laps_range()[1]:
                self.caution_notified = True
                return "warn"
            return "pits" if opened else None

    def caution_eta(self) -> dict | None:
        """The race laps (as the leader's counter will read at the crossing) on which the caution's next steps come, for the panel and the pit-lane notice. An estimate: the laps are counted at the
        crossings of the car that leads under the caution (caution_lap), and it assumes the track clears. `pits` = the pit lane opens (None once open), `two`/`one` = the automatic "two to go"/"one to go"
        (None once called), `green` = the earliest green, `green_max` = the lap after which the "to go" is the director's."""
        with _lock:
            if not (self.caution and self.nascar):
                return None
            at = self.nascar.laps - self.caution_laps    # (lap of the crossing that will make the count k: at + k)
            nxt = self.nascar.laps + 1                   # (lap of the next crossing)
            if self.pace_car_in:
                return {"pits": None, "two": None, "one": None, "green": nxt, "green_max": nxt}
            if self.caution_notified:   # (the track did not clear in time: the "to go" is the director's, there is no lap to tell)
                return {"pits": None, "two": None, "one": None, "green": None, "green_max": None}
            if self.one_more:   # (the "one to go" may be put off by the judge of "ready", up to the lap where the director takes over)
                return {"pits": None, "two": None, "one": nxt, "green": nxt + 1, "green_max": max(nxt + 1, at + self._caution_laps_range()[1] + 1)}
            pits = at + self._pits_open_lap() if not self.caution.pits_open else None
            two, one = at + self._caution_laps_range()[0] - 1, max(at + self._caution_laps_range()[0], nxt)   # (the track not clear yet: the "to go" waits for the next clear crossing)
            return {"pits": pits, "two": two if two >= nxt else None, "one": one, "green": one + 1, "green_max": at + self._caution_laps_range()[1] + 1}

    @fieldrec.capture(_lock)
    def stage_break(self, pending_crossing: bool) -> int | None:
        """A stage break began under our caution: the pit lane opens (the stops are what the break is for) and the lap on which the green will come is returned (None without a caution of ours; 0 behind a
        pace car: its laps are not the leader's, the green depends on when it is in the pits). The automatic "to go" comes at the crossing that makes CAUTION_MIN_LAPS laps counted, the green at the next one
        (caution_lap); `pending_crossing`: the crossing that ended the stage is still to be counted."""
        with _lock:
            if not (self.caution and self.nascar):
                return None
            self.caution.open_pits()
            self._bump()
            if self._pace_leads():
                return 0
            counted = self.caution_laps + (1 if pending_crossing else 0)
            return self.nascar.laps + max(self._caution_laps_range()[0] - counted, 1) + 2

    def take_blocked_warning(self) -> bool:
        """True once, at the second restart-leader crossing that found the pace car not in the pits (its hub may not be reporting): the green has to be sent by hand."""
        with _lock:
            if self.blocked_crossings == 2:
                self.blocked_crossings = 3
                return True
            return False

    @fieldrec.capture(_lock)
    def set_pace_car(self, car: int | None, kmh: int = PACE_CAR_KMH, guid: str = "") -> None:
        if (car is not None or guid) and not PACE_MIN <= kmh <= PACE_MAX:
            raise ValueError(f"the pace of the pace car is between {PACE_MIN} and {PACE_MAX} km/h")
        with _lock:
            self.pace_car, self.pace_car_kmh, self.pace_guid = car, kmh, guid   # (a driver named but not connected: no slot yet, the guid stays)
            self.pace_car_in = self.pace_car_pitted = self.one_more = self.pace_out = self.pace_tp = False
            self.pace_park = False
            self.blocked_crossings = 0
            if car is None and self.formation:   # the pace car left in the formation: nobody leads the field any more, the green
                self._end_formation()
                self.set_flag("green", source="formation")
            if car is not None and self.caution:
                self.caution.remove(car)   # (named during a caution: it was in the frozen order)
            self._bump()
            self.audit("pace_car_config", car=car, guid=guid, kmh=kmh, source="set_pace_car", executed=True)

    @fieldrec.capture(_lock)
    def follow_pace_driver(self, car: int | None) -> None:
        """The pace car is a DRIVER (`pace_guid`, the SteamID); its slot changes when it connects or reconnects. `car` is where that driver sits now (None: not on the server): the driver stays named."""
        with _lock:
            if car == self.pace_car or not self.pace_guid:
                return
            self.set_pace_car(car, self.pace_car_kmh, self.pace_guid)

    @fieldrec.capture(_lock)
    def contact(self, now: float, car: int, other: int | None, speed: float) -> None:
        with _lock:
            if self.pace_car is not None and self.pace_car in (car, other):
                return   # the pace car is not a competitor: a touch with it makes nobody 'involved' and is no part of a pile-up
            self.watch.on_contact(now, car, other, speed)
            if self.giveback:
                self.giveback.note_contact(now, car, other)   # (who touched whom around a move off the track: for the director, not for the automatic judge)

    def _caution_step(self, flag: str, was_caution: bool, progress: dict[int, float], now: float, pits=(), completed_laps=None) -> list[tuple]:
        """The flag went to `flag`: a caution starts (freeze the order, pick the free pass) or ends. Returns actions for the adapter, which owns the names and the messages."""
        if flag in CAUTION and not was_caution:
            self.blocked_crossings, self.caution_laps, self.caution_notified = 0, -1, False
            self.line_told = {}
            self.pace_car_in = self.pace_car_pitted = self.one_more = self.go_armed = False   # a new caution: the pace car comes out again
            progress = self.without_pace_car(progress)
            held = bool(self.red_ref)
            if held:   # a restart after a red flag: the order is the F1 reference of the red, not where the cars happen to be (all in the pit lane)
                ref = {c: p for c, p in self.red_ref["progress"].items() if c in progress}
                low = min(ref.values(), default=0.0) - 1.0
                progress = {**ref, **{c: low - 0.0005 * i for i, c in enumerate(sorted(c for c in progress if c not in ref))}}
            recent = self.watch.recent_involved(now, INVOLVED_FOR)
            self.watch.clear()
            self.caution = Caution(progress, now, involved=recent, penalised={p["car_id"] for p in self.penalties}, pitted=pits, pace_only=self.nascar is None, completed_laps=None if held else completed_laps, keep_frozen=held)   # (held: the laps are the reference's, in its progress; the counters of the moment say nothing of it)
            if self.caution.pace_only:
                return []   # (no messages of the NASCAR rules: the yellow banner is already out)
            if self.nascar and self.nascar.phase == BREAK:
                self.caution.open_pits()   # (from the first instant: a report cannot be judged between the caution and the notice)
            return [("caution", self.caution.free_pass)]
        if flag not in CAUTION:
            self.caution, self.line_told = None, {}
        return []

    def configure_nascar(self, total: int, stages: list[int] | None = None, shares: tuple | None = None, next_delay_min: int | None = None) -> list[tuple]:
        """Update distance and delay atomically; an existing `next_at` is never rescheduled by a delay edit. Returns the NASCAR actions of a distance change (the white flag moves with it) for the caller to carry out."""
        actions: list[tuple] = []
        with _lock:
            if next_delay_min is not None and (type(next_delay_min) is not int or not 0 <= next_delay_min <= 60):
                raise ValueError("next_delay_min must be an integer between 0 and 60")
            if total == 0:
                self.nascar = None
                self.finish_wait = None
                self.finish_deadline = 0.0
                self.next_at = None
            elif self.nascar:
                if stages is not None or shares is not None:
                    raise ValueError("stages and shares are frozen while armed")
                if type(total) is not int or total != self.nascar.total:
                    actions = self.nascar.set_total(total) or []
            else:
                motor = Nascar(total, shares=shares if shares is not None else STAGES_DEFAULT, ends=stages)
                motor.on_flag(self.flag)
                self.nascar = motor
            if next_delay_min is not None:
                self.next_delay_s = next_delay_min * 60
            self._bump()
            return actions

    def notify(self, text: str, kind: str = "info", to: int = -1, ttl: int = NOTICE_TTL, now: float | None = None, hold: str | None = None) -> dict:
        """A message for the hub's banner (it replaces the chat line). The text is kept free of quotes and backslashes: the hub reads the JSON with patterns.
        `hold` = a tag: the message stays (kind "hold", the hub draws it every frame from the state) until the caution ends or another notice takes the same tag."""
        now = self.clock.time() if now is None else now
        with _lock:
            if hold:
                kind, ttl = "hold", HOLD_TTL
            n = {"id": next(_notice_ids), "kind": kind, "text": text.replace('"', "'").replace("\\", "/")[:160], "to": to, "until": now + ttl, "hold": hold}
            alive = [x for x in self.notices if x["until"] > now and not (hold and x.get("hold") == hold)]
            held = [x for x in alive if x.get("hold")]   # (the held ones are not pushed out by the ephemeral ones)
            self.notices = held + [x for x in alive if not x.get("hold")][-(NOTICE_MAX - 1 - len(held)):] + [n]
            self._bump()
            self.audit("notice", notice=n, executed=True)
            log.info("notice kind=%s to=%s: %s", kind, to, n["text"])
            return n

    def drop_hold(self, tag: str) -> None:
        with _lock:
            self.notices = [x for x in self.notices if x.get("hold") != tag]
            self._bump()

    def add_penalty(self, car_id: int, laps: int) -> dict:
        if not 1 <= laps <= LAPS_MAX:
            raise ValueError(f"laps is between 1 and {LAPS_MAX}")
        with _lock:
            p = {"id": next(_penalty_ids), "car_id": car_id, "type": "pits", "laps": laps}
            self._pen_at[p["id"]] = self.clock.time()   # (kept apart: the list is what the hubs read and what replays compare)
            self.penalties.append(p)
            self._bump()
            return p

    def add_stopgo(self, car_id: int, seconds: int, ref=None, merge: bool = False) -> dict:
        """A stop and go of `seconds`: served by standing still in the pit lane that long IN A ROW (under STOPGO_KMH; a service of tyres / repairs / fuel neither counts nor spoils it: _stopgo_step).
        `ref` says what is owed if it is never served: an int = the director's `LiveDue`; ("flag" | "cut", key) = the ledger row of an automatic offence (closed through `_flag_served` / `_cut_served`);
        None = nothing (practice, qualifying). The director's replaces the car's stop and go (the old one is lifted); an automatic one (`merge`) joins it: the longest of the two is stood, and standing it serves both."""
        with _lock:
            old = self.stopgos.get(car_id)
            refs = [ref] if ref is not None else []
            if old and merge:
                seconds, refs = max(seconds, old["need"]), old["refs"] + refs
            elif old:
                self._stopgo_close(old, False)   # (the one it replaces is not owed any more)
            sg = {"id": next(_penalty_ids), "car_id": car_id, "need": seconds, "acc": 0.0, "last": None, "refs": refs}
            self.stopgos[car_id] = sg
            self._bump()
            return sg

    def _stopgo_close(self, sg: dict, served: bool) -> None:
        """A stop and go ended (served, or lifted by the director): what it owed is closed. Under the lock."""
        for ref in sg["refs"]:
            if isinstance(ref, int):
                self.stopgo_settled.append((ref, sg["car_id"], served))
            elif ref[0] == "flag":
                _flag_served.add(ref[1])
            else:
                _cut_served.add(ref[1])

    def _stopgo_step(self, car_id: int, now: float, kmh: float | None, svc: bool) -> None:
        """One pit-lane report of a car that owes a stop and go (under the lock). Service (`svc`): the count is 0 and waits, so the time stood AFTER the service is what counts; a speed of STOPGO_KMH or more, or a reading
        that is missing: back to 0 too. Served when `need` seconds in a row were counted: the stop and go is lifted."""
        sg = self.stopgos.get(car_id)
        if not sg:
            return
        if svc or kmh is None or kmh >= STOPGO_KMH:
            sg["acc"], sg["last"] = 0.0, None
        else:
            last = sg["last"]
            sg["acc"] = sg["acc"] + (now - last) if last is not None and 0 < now - last <= STOPGO_GAP_S else 0.0
            sg["last"] = now
            if sg["acc"] >= max(sg["need"] - STOPGO_TOL_S, sg["need"] / 2):
                del self.stopgos[car_id]
                self._stopgo_close(sg, True)
                self.audit("stopgo_served", car=car_id, seconds=sg["need"], executed=True)
        self._bump()

    def take_stopgo_settled(self) -> list[tuple[int, int, bool]]:
        with _lock:
            out, self.stopgo_settled = self.stopgo_settled, []
            return out

    def clear_penalty(self, penalty_id: int) -> bool:
        with _lock:
            for car, sg in list(self.stopgos.items()):   # (a stop and go lifted by the director: its due is settled as not owed)
                if sg["id"] == penalty_id:
                    del self.stopgos[car]
                    self._stopgo_close(sg, False)
                    self._bump()
                    return True
            n = len(self.penalties)
            self.penalties = [p for p in self.penalties if p["id"] != penalty_id]
            self._pen_at.pop(penalty_id, None)
            if len(self.penalties) != n:
                self._bump()
            return len(self.penalties) != n

    # ---- the VSC monitor ------------------------------------------------------------------------------------------------------------------------------------------------
    @fieldrec.capture(_lock)
    def hub_alive(self, car_id: int, now: float | None = None) -> None:
        """The hub of that car spoke just now."""
        self._hub_seen[car_id] = self.clock.time() if now is None else now

    def restore_view(self) -> dict | None:
        """What a restarted manager needs to put the director's flag back: {flag, pace_kmh, tolerance_kmh, penalty} for a yellow / VSC / FCY, None for anything else (green, red, the caution machine are not restored)."""
        with _lock:
            if self.flag not in ("yellow", *SLOWING) or self.formation:
                return None
            if self.nascar is not None or self.caution:   # a caution (NASCAR's, or a yellow behind the pace car): only the yellow and the pace car are put back, as a plain caution (no stages, no order, no free pass: the owner's rule)
                return {"flag": "yellow", "pace_kmh": None, "tolerance_kmh": self.tolerance_kmh, "penalty": None, "caution": True, "pace_out": bool(self.pace_out)} if self.flag == "yellow" else None
            return {"flag": self.flag, "pace_kmh": self.pace_kmh, "tolerance_kmh": self.tolerance_kmh, "penalty": dict(self.vsc_penalty or {}) or None}

    def hub_blind(self, car_id: int, now: float) -> bool:
        """True when the hub of that car went silent BEFORE the neutralization began and has not come back: it could not have shown him the flag, so the VSC/FCY judge must not punish him
        (a hub that was heard after the deployment keeps the flag in memory, and a car whose hub was never heard is judged as always)."""
        seen = self._hub_seen.get(car_id)
        return seen is not None and seen < self.vsc_start and now - seen > HUB_SILENT_S

    @fieldrec.capture(_lock)
    def report_pit(self, car_id: int, in_pit: bool, now: float | None = None, kmh: float | None = None, stop: dict | None = None, svc: bool = False) -> None:
        """The hub of that car says whether it is in the pit lane. Only a yes is kept (a no never cancels one), and it expires: see the module docstring. `kmh` = the manager's own reading of the car's speed
        (a visit in which the car stood still is a stop, not a drive-through); a no ends the visit (`_close_visit`)."""
        self._hub_seen[car_id] = self.clock.time() if now is None else now   # (recorded with this call: no second tape entry)
        c = (stop or {}).get("cname") or (stop or {}).get("cto")
        if c is not None and car_id != self.pace_car:
            self.tyre_now[car_id] = str(c)
        if not in_pit:
            with _lock:
                if car_id in self.stopgos:   # (left the pit lane: what it had stood does not count)
                    self.stopgos[car_id]["acc"], self.stopgos[car_id]["last"] = 0.0, None
                if car_id in self._visit_start:   # (a "no" also comes every few seconds under a caution from a car on the track: only the end of a real visit is a stop)
                    self._mpit_visit(car_id, car_id in self._visit_stopped, stop or {})
                    if car_id in self._visit_stopped:   # (the manager saw it stand still; a hub that sends no time leaves none, not the previous stop's)
                        self.pit_last_ms.pop(car_id, None)
                        if (stop or {}).get("lane"):
                            self.pit_last_ms[car_id] = (str(stop.get("guid") or ""), stop["lane"])
                self._still_from.pop(car_id, None)
                self._still_for.pop(car_id, None)
                self._close_visit(car_id)
            return
        if in_pit:
            with _lock:
                self._pit_lap.add(car_id)
                self._pit_seen[car_id] = self.clock.time() if now is None else now
                self._pit_visit(car_id, self._pit_seen[car_id])
                self._visit_start.setdefault(car_id, self._pit_seen[car_id])
                if car_id in self.stopgos:
                    self._stopgo_step(car_id, self._pit_seen[car_id], kmh, svc)
                if kmh is not None and kmh < DT_STOP_KMH:   # ponytail: the speed is read when a report comes (every 1-3 s): a stop shorter than that is not seen. A real stop (tyres, fuel) is longer; a sampled minimum speed if it ever matters
                    self._visit_stopped.add(car_id)
                    at = self._pit_seen[car_id]
                    self._still_for[car_id] = max(self._still_for.get(car_id, 0.0), at - self._still_from.setdefault(car_id, at))
                elif kmh is not None:
                    self._still_from.pop(car_id, None)
                # Keep the return command through parking: pit-lane entry is not
                # the box, and switching to wait would release the hub's brake.
                if car_id == self.pace_car and self.pace_car_in:
                    if not self.pace_car_pitted:
                        log.info("pace car %s reported the pit lane after to go", car_id)
                    self.pace_car_pitted = True
                if self.caution:
                    self.caution.pitted.add(car_id)   # (in the pits during a caution: out of the free pass, to the pit group of the restart)
                    if car_id != self.pace_car:
                        self.caution.pit_enter(car_id)

    def race_started(self, now: float) -> bool:
        """acServer's own lights went out this long ago (its session clock): before that, everybody stands on the grid and nothing is an incident."""
        return self.race_t0 is None or (self.race_t0 > 0 and now >= self.race_t0 + self.neutralization_rule.get("arm_after_start_s", 3))

    def on_track(self, car: int, sample) -> bool:
        """Has this car raced since the start in its current continuous stretch? (A stopped car that never did is no hazard: the grid, the garage, a spectator, a car back in its box by Escape.)"""
        return sample is not None and self._moved.get(car) == (sample.generation, sample.epoch)

    @fieldrec.capture(_lock)
    def incident_step(self, speeds: dict[int, float], field, now: float, connected=None) -> tuple[dict | None, list[tuple]]:
        """One look for an incident while racing under green. -> (the new proposal, actions): with `auto_yellow` the yellow is already out (actions are the NASCAR ones to carry out)."""
        with _lock:
            rule = self.neutralization_rule
            mono = self.clock.monotonic()
            samples = field.samples()
            if self.race_started(now):   # who has raced since the lights, and in which continuous stretch (a teleport or a new driver in the slot starts it again)
                for c, v in speeds.items():
                    if (sm := samples.get(c)) is not None and v >= MOVING_KMH and 0 <= mono - sm.stamp <= rule.get("stale_telemetry_s", 1.5):
                        self._moved[c] = (sm.generation, sm.epoch)
            else:
                self._moved.clear()
            self.neutralization_clear_tick(samples, speeds, mono, now, connected)
            if self._hold_armed is not None and self._hold_go is None and any(v > START_HOLD_MOVE_KMH for c, v in speeds.items() if c != self.pace_car):   # (the pace car leaves the pits during the countdown: it is not the lights)
                self._hold_go = mono   # (the lights went out: the first row is free from the start, the rest follow every step)
                self.audit("start_hold_go", id=self._hold_id, executed=True)
            if self.flag in CAUTION and mono - self._audit_last_status >= 5:
                self.audit("neutralization_status", flag=self.flag, pacecar=self.pace_car_state(),
                           leader=max((c for c in samples if c != self.pace_car), key=lambda c: samples[c].progress, default=None),
                           laps=self.caution_laps, green_laps=self._green_laps, speeds=speeds, slow=sorted(self.watch._limp),
                           stopped=[c for c, v in speeds.items() if c != self.pace_car and v <= STOP_KMH], executed=False)
                self._audit_last_status = mono
            if not self.nascar:
                mode = "off" if "neutralization" in self.auto_off else rule.get("mode", "off")
                mono = self.clock.monotonic()
                samples = {c: s for c, s in field.samples().items() if c != self.pace_car and c not in self.neutralization_excluded}
                in_pit = {c for c, t in self._pit_seen.items() if now - t < PIT_RECENT} | self.boxed
                racing = (self.session_ref or {}).get("session_type") == RACE_TYPE and self.race_started(now) and (self.flag == "green" or (self.flag in SLOWING and self._neutralization_flag and not self.pace_out)) and not self.formation   # (never on the grid, nor once the white flag is out: the last lap keeps only the local danger warning)
                stale = sorted(c for c, sample in samples.items() if not 0 <= mono - sample.stamp <= rule.get("stale_telemetry_s", 3))
                gate = (mode, racing, tuple(sorted(self.auto_off)), tuple(stale))
                if gate != self._audit_gate:
                    self.audit("neutralization_gate", effective_mode=mode, stale_cars=stale,
                               kill_switch="neutralization" in self.auto_off, racing=racing, rule=rule,
                               telemetry_age_s={c: mono - samples[c].stamp for c in stale}, executed=False)
                    self._audit_gate = gate
                self._spin_clear_tick(samples, speeds, in_pit, connected, mono, now, mode)
                fresh_damage = {c: level for c, (level, at) in self.damage.items() if now - at <= DAMAGE_FRESH_S}   # (a wreck: the hub's own report of its damage, recent)
                decision = self.neutralization_watch.step(mono, samples, speeds, in_pit, racing, {**rule, "mode": mode}, fresh_damage, self.track_len)
                if decision:
                    if decision["kind"] in ("spin", "stopped", "wreck", "immobile"):   # (a stopped car: its end is judged the same whichever step of the stop we are at)
                        for c in [*decision["cars"], *decision.get("spin_cars", ())]:
                            sample = samples[c]
                            if decision["kind"] == "spin" or c in decision.get("spin_cars", ()) or c not in self._spins:
                                self._spins[c] = {"generation": sample.generation, "since": None, "last": mono}
                    category = rule.get("category", "")
                    target = "local"
                    if decision["kind"] == "pileup":
                        target = rule["mode_by_category"].get(category, rule.get("default_mode", rule["pileup"]["escalate_to"]))
                    elif decision["kind"] == "stopped":   # a car stopped on the track: the VSC / FCY this server selected (its category's, else the default)
                        target = rule["mode_by_category"].get(category, rule.get("default_mode", "VSC"))
                    elif decision["kind"] in ("wreck", "immobile"):   # a wreck, or a car that cannot move: the safety car
                        target = "SC"
                    if decision["kind"] == "pileup" and len(decision["cars"]) >= rule["severe"]["cars"]:
                        target = "SC"
                        decision["cars"] = sorted(decision["events"])
                    self.autoflags.log.append({**decision, "op": "open", "decision": target, "mode": mode,
                                              "state": self.flag, "timestamp": now, "category": category})
                    evidence = {"decision": decision, "target": target, "rule": rule,
                                "samples": {c: {"age_s": mono - sample.stamp, "generation": sample.generation, "epoch": sample.epoch}
                                            for c, sample in samples.items()}, "in_pit": sorted(in_pit), "thresholds": raceaudit.thresholds(incident_rules)}
                    self.audit("neutralization_decision", **evidence, executed=False)
                    if mode == "live" and target == "SC":
                        if mono < self._sc_cooldown_until:
                            self.audit("neutralization_discard", reason="cooldown", **evidence, executed=False)
                            return None, []
                        pace = field.samples().get(self.pace_car)
                        if pace is None or not 0 <= mono - pace.stamp <= rule["stale_telemetry_s"]:   # no pace car to lead a safety car: a full course yellow instead (a server with nobody at the desk must not do nothing)
                            self.audit("neutralization_degraded", reason="pace_unavailable", to="FCY", **evidence, executed=True)
                            target = "FCY"
                    if mode == "live" and target == "SC":
                        if self.flag in SLOWING:
                            # End the virtual caution through the existing cleanup before starting a fresh SC.
                            self.set_flag("green", now=now, source="incident", field=field)
                        actions = self.set_flag("yellow", now=now, source="incident", field=field)
                        self._neutralization_sc = True
                        self.audit("neutralization_applied", **evidence, executed=True)
                        self.notify({"wreck": "SAFETY CAR AUTOMÁTICO: choque grave", "immobile": "SAFETY CAR AUTOMÁTICO: coche inmovilizado en pista"}.get(decision["kind"], "SAFETY CAR AUTOMÁTICO: accidente muy grave"), "flag")
                        return None, actions
                    if mode == "live" and target in ("VSC", "FCY") and self.flag in ("green", "white"):
                        v = rule.get("vsc")   # how this server runs a VSC / FCY (Reglas del servidor); an old rule without it keeps the pace car's speed and the defaults
                        actions = self.set_flag(target.lower(), v["fcy_kmh" if target == "FCY" else "vsc_kmh"] if v else self.pace_car_kmh, **({"grace_s": v["grace_s"], "tolerance_kmh": v["tolerance_kmh"],
                                                "penalty": {"kind": v["penalty"], "laps": v["laps"], "warnings": v["warnings"], "severe_s": v["severe_s"]}} if v else {}),
                                                now=now, source="incident", field=field)
                        self.audit("neutralization_applied", **evidence, executed=True)
                        return None, actions
                return None, []
            racing = bool(self.nascar and self.nascar.phase in ("racing", "ot_run") and self.nascar.laps >= 1 and self.flag in ("green", "white"))
            in_pit = {car for car, t in self._pit_seen.items() if now - t < PIT_RECENT}
            prop = self.watch.step(now, {c: v for c, v in speeds.items() if c != self.pace_car}, in_pit, racing)
            if not prop:
                return None, []
            self.audit("nascar_incident", proposal=prop, speeds=speeds, executed=self.auto_yellow)
            actions: list[tuple] = []
            if self.auto_yellow:
                actions = self.set_flag("yellow", now=now, source="incident", field=field)
            else:
                self._bump()
            return prop, actions

    def _spin_clear_tick(self, samples, speeds, in_pit, connected, mono, now, mode):
        if mode == "off":
            for state in self._spins.values():
                state["since"] = None
            return
        rule = self.neutralization_rule
        spin = rule["spin"]
        roster = set(connected) if connected is not None else set(samples)
        involved = self.track_clear({}, {}, now).involved
        for car, state in list(self._spins.items()):
            sample = samples.get(car)
            retired = car not in roster or (sample is not None and sample.generation != state["generation"])
            fresh = sample is not None and 0 <= mono - sample.stamp <= rule["stale_telemetry_s"]
            recovered = retired or car in in_pit or (fresh and math.isfinite(speeds.get(car, float("nan")))
                                                     and speeds[car] > spin.get("resume_kmh", 30))
            if mono - state["last"] > rule["stale_telemetry_s"]:
                state["since"] = None
            state["last"] = mono
            if not recovered or involved:
                state["since"] = None
                continue
            if state["since"] is None:
                state["since"] = mono
            if mono - state["since"] >= spin.get("clear_s", 5):
                self.audit("spin_cleared", car=car, reason="retired" if retired else "pits" if car in in_pit else "resumed",
                           clear_s=spin.get("clear_s", 5), executed=False)
                self.autoflags.log.append({"op": "close", "decision": "spin_cleared", "cars": [car],
                                          "mode": mode, "timestamp": now})
                del self._spins[car]

    @fieldrec.capture(_lock)
    def restart_plan(self, progress: dict[int, float], to_go: int = 1) -> tuple[list[int], list[int], set[int]] | None:
        """The director calls 'to go': see Caution.call_restart. None when no caution of ours is being run."""
        with _lock:
            if not self.caution:
                return None
            c, now = self.caution, self.clock.time()
            exits = self._pit_exits(c)
            line = c.line_up({car for car, t in self._pit_seen.items() if now - t < PIT_CLEAR}, exits) if c.pace_only and self._is_race() else None
            plan = c.call_restart(self.without_pace_car(progress), exits=exits, line=line)
            if to_go == 2 and not self.pace_car_in:   # one more lap behind the pace car: caution_lap makes it the "one to go"
                self.one_more = True
            elif not self.pace_car_in:   # (a second "to go" does not forget that the pace car already pitted)
                self.one_more = False
                self.pace_car_in, self.pace_car_pitted, self.blocked_crossings, self.go_armed, self.go_early = True, False, 0, False, 0   # "to go": the pace car goes into the pits and the leader controls the restart
            self._bump()
            self.audit("restart_plan", order=plan[0], waved=plan[1], choosers=sorted(plan[2]), to_go=to_go, executed=True)
            log.info("restart plan: order=%s waved=%s choosers=%s pace_car=%s", plan[0], plan[1], sorted(plan[2]), self.pace_car)
            return plan

    def _pit_exits(self, c) -> list[int]:
        """The cars that pitted under caution `c`, in the order they left the pit lane: by the hub's LAST pit-lane report, the ones still in the lane (a report in the last PIT_CLEAR s) after every car that is
        out. None after a red flag (`keep_frozen`): its restart is the reference grid, all of them come out of the pits."""
        if c.keep_frozen:
            return []
        now = self.clock.time()
        last = lambda car: self._pit_seen.get(car, float("-inf"))
        place = {car: i for i, car in enumerate(c.frozen)}
        lane = lambda car: now - last(car) < PIT_CLEAR
        return sorted(c.pitted, key=lambda car: (lane(car), 0.0 if lane(car) else last(car), place.get(car, len(place))))   # (the ones still in the lane keep their frozen place: their last report only says who happened to report last)

    def line_up(self, progress: dict[int, float]) -> tuple[list[int], dict[int, int]]:
        """(the order the field restarts in as it stands, {car lining up too early: the car to line up behind}) under a caution of a race; empty otherwise. The pit lane report of the last seconds moves a car to the tail."""
        with _lock:
            c = self.caution
            if not c or not self._is_race():
                return [], {}
            now = self.clock.time()
            order = [car for car in c.restart if car not in c.gone] if c.restart else c.line_up({car for car, t in self._pit_seen.items() if now - t < PIT_CLEAR}, self._pit_exits(c))   # (after the "to go" the line is the restart that was called: what is said is what happens)
            pace = progress.get(self.pace_car) if self._pace_leads() else None
            return order, c.early_formers(self.without_pace_car(progress), pace, order)

    @fieldrec.capture(_lock)
    def caution_tick(self, progress: dict[int, float], speeds: dict[int, float], now: float) -> list[tuple]:
        """One step of the caution being run: the free pass lost to the pits, the cars that passed. Returns actions for the adapter; a violator already has its drive-through listed."""
        with _lock:
            c = self.caution
            if not c:
                return []
            out: list[tuple] = []
            if self.pace_car_in and not self.go_armed:   # (the car that takes the restart seen in the middle of its lap: its next crossing is the one that brings the green)
                lead = c.restart[0] if c.restart else (self.pace_car if self._pace_leads() else None)
                if lead in progress and GO_ARM_FROM <= progress[lead] % 1.0 <= GO_ARM_TO:
                    self.go_armed = True
                    self.audit("restart_armed", leader=lead, progress=progress[lead], executed=True)
            if self._is_race():   # (every server, NASCAR or not: a car that spins or stops on the track goes to the back of the restart line)
                pace_kmh = speeds.get(self.pace_car) if self._pace_leads() else max(speeds.values(), default=None)
                exempt_now = {car for car, t in self._pit_seen.items() if now - t < PIT_RECENT}
                for car in c.check_spins(speeds, pace_kmh, exempt_now, self.without_pace_car(progress), now):
                    out.append(("spun", car))
                    self.audit("caution_spin", car=car, executed=True)
                if out:
                    self._bump()
            if c.pace_only:
                return out   # (practice behind a pace car: nobody is judged)
            if c.free_pass is not None and c.free_pass in c.pitted:
                out.append(("no_free_pass", c.void_free_pass()))
            exempt = {car for car, t in self._pit_seen.items() if now - t < PIT_RECENT}
            for car in c.check(self.without_pace_car(progress), speeds, now, exempt):
                self.add_penalty(car, VIOLATION_LAPS)
                out.append(("violation", car))
            serving = {p["car_id"] for p in self.penalties}
            for car in c.pit_breakers(serving):
                self.add_penalty(car, VIOLATION_LAPS)
                out.append(("pit_violation", car))
            if out:
                self.audit("caution_judge", decisions=out, progress=progress, speeds=speeds, exempt=sorted(exempt), executed=True)
                self._bump()
            return out

    @fieldrec.capture(_lock)
    def pit_exception(self, car: int, allowed: bool) -> bool:
        """The director lets a car into the closed pit lane (or not any more). False when no caution of ours is being run."""
        with _lock:
            if not self.caution:
                return False
            self.caution.pit_allow(car, allowed)
            if allowed:   # (the notice in the same step: a green cannot come between the permission and its notice and leave the notice behind)
                self.notify("BOXES: tienes permiso para entrar", "race", car, hold=f"pitok-{car}")
            else:
                self.drop_hold(f"pitok-{car}")
            self._bump()
            return True

    def grace_left(self, now: float | None = None) -> int:
        with _lock:
            if self.flag not in SLOWING:
                return 0
            return max(0, math.ceil(self.grace_end - (self.clock.time() if now is None else now)))

    @fieldrec.capture(_lock)
    def autoflags_tick(self, samples: dict, speeds: dict[int, float], length: float | None, mono: float, now: float) -> None:
        """One look for the blue flag and the danger warning (shadow). `mono`: self.clock.monotonic(), the clock of the field's samples; `now`: wall clock, the one of the pit reports."""
        with _lock:
            if length:
                self.reflaps.track_m = length   # (a reference lap too quick for the track's length is not a lap)
            racing = self._sanctioned() and self.flag in ("green", "white")
            in_pit = {car for car, t in self._pit_seen.items() if now - t < PIT_RECENT}
            pc = self.pace_car
            self.autoflags.modes = {k: ("off" if k in self.auto_off else v) for k, v in self.flag_modes.items()}
            if self.oval:
                self.autoflags.modes["danger"] = "off"   # an oval: the cars run flat out past a wreck for laps, a distance warning means nothing; a ROAD layout keeps it, NASCAR rules or not
            if self.nascar or not self._is_race():
                self.autoflags.modes["blue"] = "off"   # NASCAR: a lapped car need not give way; outside a race nobody laps anybody (the laps of a car are only how many it has driven)
            rule = self._blue_rule()
            self.pace.configure(rule["pace_laps"], rule["pace_margin_pct"])
            self.autoflags.pace_ok = self.pace.quicker
            if self.flag not in ("green", "white"):
                self._neutral_end = now
            for c, g in self.audit_guids.items():   # (and so does a slot whose driver is not the one its laps came from)
                if g and self._pace_owner.get(c, g) != g:
                    self.pace.forget(c); self._pace_owner[c] = g
            for c, smp in samples.items():   # (a slot that changed hands starts from no pace)
                if self._pace_gen.get(c, smp.generation) != smp.generation:
                    self.pace.forget(c)
                self._pace_gen[c] = smp.generation
            previous = self.autoflags.sequence
            self.autoflags.step(mono, {c: s for c, s in samples.items() if c != pc}, {c: v for c, v in speeds.items() if c != pc}, in_pit, length, racing)

            generated = self.autoflags.sequence - previous
            retained = min(generated, len(self.autoflags.log))
            if generated > retained:
                self.audit("audit_gap", source="automatic_flag", lost=generated - retained, executed=False)
            for event in list(self.autoflags.log)[-retained:] if retained else ():
                flag_mode = self.autoflags.modes.get(event["kind"], "off")
                self.audit("automatic_flag", event=event, flag_mode=flag_mode, speeds=speeds,
                           length_m=length, thresholds=raceaudit.thresholds(flag_rules),
                           executed=flag_mode == "live")
            self._blue_judge(mono, now, racing and self.autoflags.modes.get("blue") == "live", samples)
            self._flag_judges(samples, speeds, mono, now, racing, in_pit)

    @fieldrec.capture(_lock)
    def lap_done(self, car: int, ms: int, cuts: int, laps: int, now: float, guid: str = "") -> None:
        """A car completed a lap (ACSP): it feeds the pace of the blue flag when it is a CLEAN lap (not the first, no server cut, no pit-lane pass, begun under green or white, not the pace car). `guid` is the driver
        in the slot now: a slot that changed hands starts from no pace, whatever the field's samples have already noticed."""
        with _lock:
            self._laps_of[car] = laps   # (a new pass through the pit lane needs a lap completed since the last pit-speed sanction)
            if car in self._visit_start and now - self._pit_seen.get(car, -1e9) > PIT_CLEAR:
                self._close_visit(car)   # (under green the hub only reports while the car is IN the pit lane: the lap that follows ends the visit)
            if guid and self._pace_owner.get(car, guid) != guid:
                self.pace.forget(car)
            if guid:
                self._pace_owner[car] = guid
            clean = (bool(guid) and laps >= 2 and not cuts and car not in self._pit_lap and car != self.pace_car and self.flag in ("green", "white")
                     and now - ms / 1000.0 >= self._neutral_end and (self.session_ref or {}).get("session_type") == RACE_TYPE)
            self.pace.lap(car, ms, clean)
            if laps > 0 and car != self.pace_car:
                self.lap_times.setdefault(laps, {})[car] = now
                for old_lap in [n for n in self.lap_times if n < laps - 3]:
                    del self.lap_times[old_lap]
            self._flags_lap(car, car in self._pit_lap, now)
            self._mpit_lap(car, laps, now)

    def _rule(self, kind: str) -> dict:
        return (self.rules or FLAG_DEFAULTS)[kind]

    def _blue_rule(self) -> dict:
        return self._rule("blue")

    def _blue_left(self, pair: tuple, rule: dict, mono: float) -> tuple[float, str]:
        """What is left of the permission and its unit ("s", "c" corners, "l" laps). Corners and laps are those driven by the car shown the flag since it appeared; without the
        progress of that car, or the corners of the track, it is the time."""
        mode = rule.get("mode", "time")
        p0, p1 = self.blue_from.get(pair), self.blue_at.get(pair[0])
        if p0 is not None and p1 is not None:
            if mode == "laps":
                return max(0, rule.get("yield_laps", 1) - (math.floor(p1) - math.floor(p0))), "l"
            if mode == "corners" and self.blue_geo:
                done = sum(math.floor(p1 - out) - math.floor(p0 - out) for _in, out in self.blue_geo["corners"])
                return max(0, rule.get("yield_corners", 3) - done), "c"
        return max(0, rule["yield_s"] - (mono - self.blue_since.get(pair, mono))), "s"

    def _blue_room(self, pair: tuple, rule: dict) -> bool:
        """The count is over: has the car had room to give way and not used it? With `room_m` and a known track it has a whole straight that long, up to the next corner: the
        offence is when it leaves it with the flag still up. A count that runs out far into a straight leaves that one alone."""
        room = rule.get("room_m", 0)
        if not room or not self.blue_geo:
            return True
        at = self.blue_at.get(pair[0])
        if at is None:
            return False
        into = [(at - a) % 1.0 for a, b in trackshape.room_straights(self.blue_geo, room) if (at - a) % 1.0 <= (b - a) % 1.0]
        was = self.blue_room.get(pair)
        if not into:
            if was:
                return True
            self.blue_room[pair] = False   # (seen off a straight: the next one is whole)
        elif was is False or (was is None and into[0] * self.blue_geo["length_m"] <= BLUE_ROOM_LATE_M):
            self.blue_room[pair] = True
        elif was is None:
            self.blue_room[pair] = None
        return False

    def _blue_judge(self, mono: float, now: float, live: bool, samples: dict | None = None) -> None:
        """The blue flag's countdown and offences: a pair that has had its blue for `yield_s` seconds without it going away commits ONE offence of the car in front (per appearance of the flag). Under the lock."""
        rule = self._blue_rule()
        pairs = set(self.autoflags.blue)
        for k in [k for k in self.blue_since if k not in pairs]:
            del self.blue_since[k]; self.blue_ignored.discard(k); self.blue_from.pop(k, None); self.blue_room.pop(k, None)
        self.blue_at = {car: s.progress for car, s in (samples or {}).items()}
        for k in pairs:
            self.blue_since.setdefault(k, mono)
            s = (samples or {}).get(k[0])
            if s is not None:
                if self.blue_epoch.get(k) != (s.epoch, s.generation):   # (a teleport or another driver: the count of corners / laps starts again, never a false offence)
                    self.blue_epoch[k] = (s.epoch, s.generation)
                    self.blue_from[k] = s.progress
                    self.blue_room.pop(k, None)
        for k in [k for k in self.blue_epoch if k not in pairs]:
            del self.blue_epoch[k]
        if not (live and rule["ladder"]):
            return
        for (a, b), since in list(self.blue_since.items()):
            if (a, b) not in self.blue_ignored and self._blue_left((a, b), rule, mono)[0] <= 0 and self._blue_room((a, b), rule):
                self.blue_ignored.add((a, b))
                self._blue_offence(a, b, rule, now)

    def _blue_offence(self, car: int, by: int, rule: dict, now: float) -> None:
        self._flag_sanction("blue", car, rule, now, by=by)

    def _flag_sanction(self, kind: str, car: int, rule: dict, now: float, conduct: bool = True, **info) -> bool:
        """ONE offence of `car` against the flag `kind`: the n-th of this driver takes the ladder's n-th step (0 = a drive-through now, N = N s on the result; the last step repeats), written as a `FlagDue`
        (a drive-through nobody serves costs `unserved_s`). A driver who is not known is never sanctioned (a slot can change hands). Under the lock. True when it was sanctioned."""
        guid = str(self.audit_guids.get(car) or "")
        if not guid:
            self.audit("flag_offence_unattributed", flag=kind, car=car, executed=False, **info)
            return False
        n = self.flag_count.get((guid, kind), 0) + 1
        self.flag_count[(guid, kind)] = n
        ladder = rule["ladder"]
        if not ladder:   # (no sanction configured: written down only)
            self.audit("flag_offence", flag=kind, car=car, driver=guid, seq=n, step=None, executed=False, **info)
            return False
        step = ladder[min(n - 1, len(ladder) - 1)]
        kind_s, val = decode_step(step, CUT_DT_LAPS)   # ("time", s) | ("dt", laps) | ("stopgo", s)
        if len(_flag_dues_pending) >= MAX_FLAG_DUES_PENDING:   # (nowhere to write it down: nobody is sanctioned for what could not be recorded)
            log.error("flags: pending ledger full; offence dropped: %s car %s", kind, car)
            self.flag_count[(guid, kind)] = n - 1
            return False
        busy = any(c == car for c, _ in self.dt_open.values()) or any(c == car for c, _ in self.drs_dt_open.values()) \
            or any(c == car for c, _ in self.flag_dt_open.values()) or any(p["car_id"] == car for p in self.penalties)
        if kind_s == "dt" and not busy:
            self.add_penalty(car, val)
        if not self._is_race():   # practice / qualifying: the offence is live (a drive-through, or the stop and go) and counts for the conduct; no due is queued, or it would become a time penalty on the RACE result of the same event
            if kind_s == "stopgo":
                self.add_stopgo(car, val, merge=True)
            elif kind_s == "time" and not busy:   # (practice / qualifying: seconds cannot be served live; the offence is a drive-through)
                self.add_penalty(car, CUT_DT_LAPS)
            self.audit("flag_offence", flag=kind, car=car, driver=guid, seq=n, step=step, executed=True, persistence="live_only", **info)
            self.flag_new.append({"msg": "offence", "kind": kind, "car": car, "seq": n, "step": step if kind_s != "time" else 0, "laps": val if kind_s == "dt" else CUT_DT_LAPS})
            if conduct:
                self.conduct_add(guid, car)
            self._bump()
            return True
        key = (self.server_id, self.cuts_session_key, guid, kind, n)
        unserved = rule.get("unserved_s", 10)
        _flag_dues_pending[key] = dict(server_id=self.server_id, session_key=self.cuts_session_key, driver_guid=guid, kind=kind, seq=n, seconds=val if kind_s == "time" else unserved, ts=time.time())
        if kind_s == "dt":
            self.flag_dt_open[key] = (car, self.clock.time())
        elif kind_s == "stopgo":
            self.add_stopgo(car, val, ("flag", key), merge=True)
        self.audit("flag_offence", flag=kind, car=car, driver=guid, seq=n, step=step, executed=True, **info)
        self.flag_new.append({"msg": "offence", "kind": kind, "car": car, "seq": n, "step": step, "laps": val if kind_s == "dt" else CUT_DT_LAPS})
        if conduct:
            self.conduct_add(guid, car)
        self._bump()
        return True

    def pit_speed(self, car: int, kmh: float, now: float, guid: str | None = None) -> dict | None:
        """The hub of `car` says it is over the pit-lane limit; `kmh` is the manager's OWN reading of its speed (the hub is client evidence). One sanction per pass (PITSPEED_GAP_S): the track's penalty, a drive-through
        or seconds on the race result, through the flag ledger. None when nothing is owed."""
        with _lock:
            lim = self.pit_limit
            if not lim or car == self.pace_car or not self._sanctioned() or kmh < lim["limit_kmh"] + lim["tolerance_kmh"]:
                return None
            if guid and str(self.audit_guids.get(car) or "") != guid:
                return None   # (the slot changed hands since the monitor last looked: the driver who was reported is not the one who would be sanctioned)
            if car not in self._visit_start:
                return None   # (the hub does not have it in the pit lane now: it left (or never came in) before this report landed, and a speed read out on the track is no pit-lane speed)
            last = self._pitspeed_at.get(car)
            if last is not None and (now - last < PITSPEED_GAP_S or self._laps_of.get(car, 0) <= self._pitspeed_lap.get(car, -1)):
                return None   # (one sanction per pass: the next one needs a lap completed since, which a new pass through the pit lane brings; the hub's pit reports also come while it STAYS there)
            if not self._flag_sanction("pitspeed", car, {"ladder": [lim["penalty_s"]], "unserved_s": 10}, now, kmh=round(kmh), limit=lim["limit_kmh"]):
                return None
            self._pitspeed_at[car] = now
            self._pitspeed_lap[car] = self._laps_of.get(car, 0)
            for m in reversed(self.flag_new):   # (the notice says how fast and what the limit is; the offence is not always the last message: a conduct warning can follow it)
                if m.get("kind") == "pitspeed" and m.get("car") == car:
                    m.update(kmh=round(kmh), limit=lim["limit_kmh"])
                    break
            return {"kmh": round(kmh), "limit": lim["limit_kmh"], "step": lim["penalty_s"]}

    def _mpit_rule(self) -> dict | None:
        """The mandatory stop rule of this race (app/rulebook.py MandatoryPitRule as a dict), None = none (or not a race)."""
        rule = (self.rules or {}).get("mandatory_pit")
        return rule if rule and self._is_race() else None

    def _mpit_visit(self, car: int, stopped: bool, stop: dict) -> None:
        """A pit-lane visit of `car` is over (its hub said it is out): `stop` = what the hub measured on its own car ({tyres: bool, fuel: litres added, cfrom / cto: compound index before / after}).
        It is THE mandatory stop when the manager saw the car stand still (`stopped`: its own reading, not the hub's), on a lap of the window, and it did what the rule asks. Under the lock."""
        rule = self._mpit_rule()
        guid = str(self.audit_guids.get(car) or "")
        if not rule or not guid or car == self.pace_car:
            return
        if stopped and stop.get("tyres"):   # (tyres are only changed standing still: a visit the manager did not see stop brings no compound)
            self.mpit_compounds.setdefault(self._mpit_key(car, guid), set()).update(c for c in (stop.get("cfrom"), stop.get("cto")) if isinstance(c, int))
        lap = self._laps_of.get(car, 0) + 1   # (the lap the car is on)
        in_window = lap >= rule["from_lap"] and (not rule["to_lap"] or lap <= rule["to_lap"])
        ok = stopped and in_window and (not rule["require_tyres"] or bool(stop.get("tyres"))) \
            and (not rule["require_fuel"] or float(stop.get("fuel") or 0) >= max(rule["min_fuel_l"], 0.5)) \
            and self._still_for.get(car, 0.0) >= rule.get("min_pit_s", 0) - 3   # (the reports come every 1-3 s: what is measured is short by up to that)
        self.audit("mandatory_pit_visit", car=car, driver=guid, lap=lap, stopped=stopped, in_window=in_window, stop=stop, valid=ok, executed=True)
        key = self._mpit_key(car, guid)
        if ok and key not in self.mpit_done:
            self.mpit_stops[key] = self.mpit_stops.get(key, 0) + 1
            if self.mpit_stops[key] >= rule.get("min_stops", 1):
                self.mpit_done.add(key)
            self._bump()

    def _mpit_key(self, car: int, guid: str) -> str:
        return f"car:{car}" if car in self.shared_cars else guid

    def _mpit_made(self, guid: str, rule: dict) -> bool:
        return guid in self.mpit_done and (not rule["two_compounds"] or len(self.mpit_compounds.get(guid, ())) >= 2)

    def _mpit_charge(self, car: int, guid: str, rule: dict, now: float, step: int) -> None:
        """The mandatory stop was not made: `step` 0 = a drive-through (its `unserved_s` on the result if never served), N = N s on the result. Once per driver and race. Under the lock."""
        key = self._mpit_key(car, guid)
        if self._flag_sanction("mandatory_pit", car, {"ladder": [step], "unserved_s": rule["unserved_s"]}, now, conduct=False, two_compounds=key in self.mpit_done):
            self.mpit_charged.add(key)   # (only when it was written down: a full ledger tries again at the next lap)

    def _mpit_lap(self, car: int, laps: int, now: float) -> None:
        """`car` completed lap `laps`: the window closed behind it (`to_lap`) without the stop = a drive-through. Under the lock."""
        rule = self._mpit_rule()
        guid = str(self.audit_guids.get(car) or "")
        if rule and guid and car != self.pace_car and rule["to_lap"] and laps >= rule["to_lap"] and self._mpit_key(car, guid) not in self.mpit_charged and not self._mpit_made(self._mpit_key(car, guid), rule):
            self._mpit_charge(car, guid, rule, now, 0)

    def _mpit_finish(self, now: float) -> None:
        """The chequered flag: whoever reached the window and still has not made the stop gets `unserved_s` on the result (no lap is left to serve a drive-through). Under the lock.
        ponytail: a car on its last lap that stops after the flag is still charged; nobody does that in a race."""
        rule = self._mpit_rule()
        if not rule:
            return
        for car, laps in list(self._laps_of.items()):
            guid = str(self.audit_guids.get(car) or "")
            if guid and car != self.pace_car and laps + 1 >= rule["from_lap"] and self._mpit_key(car, guid) not in self.mpit_charged and not self._mpit_made(self._mpit_key(car, guid), rule):
                self._mpit_charge(car, guid, rule, now, rule["unserved_s"])

    def mpit_view(self) -> dict | None:
        """The mandatory stop for the hub and the director: the rule, and the cars (slots now) that made it / were sanctioned for it. None = no rule."""
        rule = self._mpit_rule()
        if not rule:
            return None
        cars = {c: self._mpit_key(c, str(g or "")) for c, g in self.audit_guids.items()}
        return {**rule, "made": sorted(c for c, g in cars.items() if g and self._mpit_made(g, rule)), "charged": sorted(c for c, g in cars.items() if g in self.mpit_charged)}   # (slots, not Steam IDs: the hub reads this)

    def _dt_due(self, car: int, kind: str, laps: int, seconds: int) -> None:
        """A live drive-through (VSC / FCY pace, passing under them, the orange disc not obeyed) that is also written down as a `FlagDue` of `kind`: never served before the chequered flag, it becomes
        `seconds` on the race result (app/stewards/auto.py flag_penalties, capped like every automatic time). Before, such a drive-through lived only on the car: one given in the last laps cost nothing. Under the lock."""
        if not any(c == car for book in (self.dt_open, self.flag_dt_open, self.drs_dt_open) for c, _ in book.values()) and not any(p["car_id"] == car for p in self.penalties):
            self.add_penalty(car, laps)   # (one drive-through on the car at a time, as for the flags: the game has one; a single pass through the pit lane serves every one written down)
        guid = str(self.audit_guids.get(car) or "")
        if not guid or not self._is_race():
            if not guid:
                log.warning("a %s drive-through of car %s has no driver to write it down: live only", kind, car)
            return
        if len(_flag_dues_pending) >= MAX_FLAG_DUES_PENDING:
            log.error("flags: pending ledger full; the unserved cost of a %s drive-through of car %s is not recorded", kind, car)
            return
        n = self.flag_count[(guid, kind)] = self.flag_count.get((guid, kind), 0) + 1
        key = (self.server_id, self.cuts_session_key, guid, kind, n)
        _flag_dues_pending[key] = dict(server_id=self.server_id, session_key=self.cuts_session_key, driver_guid=guid, kind=kind, seq=n, seconds=seconds, ts=time.time())
        self.flag_dt_open[key] = (car, self.clock.time())

    def _close_visit(self, car: int) -> None:
        """The pit-lane visit of `car` is over (its hub said it is out, or it completed a lap with no report since): the drive-throughs (cuts, flags, DRS) that came out BEFORE the visit began are served if
        the car never stood still in it. One issued during the visit (too fast in the pit lane) needs another pass; a stop serves nothing and the driver is told. Under the lock."""
        start = self._visit_start.pop(car, None)
        stopped = car in self._visit_stopped
        self._visit_stopped.discard(car)
        if start is None:
            return
        if stopped and car != self.pace_car:
            self.pit_stops[car] = self.pit_stops.get(car, 0) + 1
        served_pen = {p["id"] for p in self.penalties if p["car_id"] == car and start > self._pen_at.get(p["id"], float("inf"))}
        if not stopped and served_pen:   # the drive-through the director (or a ladder step) listed is served by the pass: it leaves the list, or it would block every later one of this car for the whole session
            self.penalties = [p for p in self.penalties if p["id"] not in served_pen]
            for i in served_pen:
                self._pen_at.pop(i, None)
            self._bump()
        due = [(book, key) for book in (self.dt_open, self.flag_dt_open, self.drs_dt_open) for key, (c, issued) in book.items() if c == car and start > issued]
        if not due:
            return
        self.audit("drive_through_visit", car=car, served=not stopped, stopped=stopped, open=len(due), executed=True)
        if stopped:   # a stop serves no drive-through ... but the orange disc's: the car came in to be repaired, which is what the disc asked
            for key in [k for b, k in due if b is self.flag_dt_open and k[3] == "meatball"]:
                del self.flag_dt_open[key]
                _flag_served.add(key)
            self.flag_new.append({"msg": "dt_stop", "car": car})
            self._bump()
            return
        for book, key in due:
            del book[key]
            if book is self.flag_dt_open:
                _flag_served.add(key)
            elif book is self.drs_dt_open:
                _drs_served.add(key)
            elif key in self._manual_dt_keys:
                self._manual_dt_keys.discard(key)
            else:
                _cut_served.add(key)

    def conduct_add(self, guid: str, car: int | None = None) -> None:
        """One more sanction on this driver's conduct (any flag, DRS, a round of the cuts ladder): the black-and-white flag warns him at `bw_at`, the black one comes at `black_at` (rule `black`)."""
        rule = self._rule("black")
        n = self.conduct[guid] = self.conduct.get(guid, 0) + 1
        if car is None:
            car = next((c for c, g in self.audit_guids.items() if g == guid), None)
        if car is None or guid in self.black:
            return
        if n >= rule["black_at"]:   # (the owner's rule: the sanctions of the race add up to the black flag; the black flag itself only disqualifies if it is ignored)
            self.black[guid] = {"car": car, "laps": rule["pit_laps"], "since": self.clock.time()}
            self.flag_new.append({"msg": "black", "car": car, "laps": rule["pit_laps"]})
            self.audit("black_flag", car=car, driver=guid, conduct=n, why="conduct", executed=self.flag_modes.get("black") == "live")
            self._bump()
        elif n >= rule["bw_at"] and guid not in self.bw_shown:
            self.bw_shown.add(guid)
            self.flag_new.append({"msg": "bw", "car": car, "n": n})
            self.audit("bw_flag", car=car, driver=guid, conduct=n, executed=self.flag_modes.get("black") == "live")
            self._bump()

    def _pit_visit(self, car: int, at: float) -> None:
        """A car came into the pit lane (reported at `at`): the orange disc and the black flag given BEFORE that are served (the conduct starts again). A car that was already in the pits when it got the flag has to come in again."""
        guid = str(self.audit_guids.get(car) or "")
        if not guid:
            return
        if guid in self.meatball and at > self.meatball[guid]["since"]:
            del self.meatball[guid]
            self.audit("meatball_served", car=car, driver=guid, executed=True)
        if guid in self.black and at > self.black[guid]["since"]:
            del self.black[guid]; self.conduct[guid] = 0; self.bw_shown.discard(guid)
            self.audit("black_served", car=car, driver=guid, executed=True)

    def driver_marks(self, now: float) -> dict:
        """What the director's table shows beside each driver (read-only, one look under the lock): who has a drive-through to serve, the black-and-white / orange / black flags, who is disqualified, who was
        reported in the pit lane in the last seconds and who was judged under a VSC/FCY; `conduct` = the sanctions of each driver in this race (by Steam ID); `mpit` = the mandatory stop (`_mpit_marks`)."""
        with _lock:
            return {"dt": {p["car_id"] for p in self.penalties}, "bw": set(self.bw_shown), "black": set(self.black), "meatball": set(self.meatball), "dsq": set(self.disqualified),
                    "conduct": dict(self.conduct), "pits": {c for c, t in self._pit_seen.items() if now - t < DRIVER_PITS_FOR}, "viol": {v["car_id"] for v in self.violations},
                    "mpit": self._mpit_marks()}

    def _mpit_marks(self) -> dict | None:
        """The mandatory stop by driver (Steam ID) for the director's table: the rule, who made it, who was sanctioned for it. None = no rule. Under the lock."""
        rule = self._mpit_rule()
        if not rule:
            return None
        by_car = {str(g): self._mpit_key(c, str(g)) for c, g in self.audit_guids.items() if g}   # (a shared car's stops are the car's: shown to whoever sits in it now)
        return {"rule": dict(rule), "made": {g for g in self.mpit_done if self._mpit_made(g, rule)} | {g for g, k in by_car.items() if self._mpit_made(k, rule)},
                "charged": set(self.mpit_charged) | {g for g, k in by_car.items() if k in self.mpit_charged}}

    def show_black(self, car: int) -> bool:
        """The DIRECTOR shows the black flag to a car: it has `pit_laps` laps to come into the pits or it is disqualified (the only way a black flag is given: no rule gives it by itself). False when the car has no
        driver, or the black flag is not live on this server (then it stays a notice only)."""
        with _lock:
            guid = str(self.audit_guids.get(car) or "")
            live = self.flag_modes.get("black") == "live" and "black" not in self.auto_off
            if not guid or car == self.pace_car or not live:
                return False
            if guid not in self.black:
                self._give_black(guid, car, "director", True)
            return True

    def _give_black(self, guid: str, car: int, why: str, live: bool) -> None:
        rule = self._rule("black")
        self.black[guid] = {"car": car, "laps": rule["pit_laps"], "since": self.clock.time()}
        self.flag_new.append({"msg": "black", "car": car, "laps": rule["pit_laps"]})
        self.audit("black_flag", car=car, driver=guid, conduct=self.conduct.get(guid, 0), why=why, executed=live)
        self._bump()

    def _flags_lap(self, car: int, in_pit_lap: bool, now: float) -> None:
        """A car completed a lap: one lap fewer to come into the pits for the orange disc (then a drive-through), for the red flag (then the disqualification) and for the black flag (then the disqualification)."""
        guid = str(self.audit_guids.get(car) or "")
        if not guid:
            return
        live = self.flag_modes.get("black") == "live" and "black" not in self.auto_off
        if self.red_since is not None and car in self.red_laps and car != self.pace_car and guid not in self.black:
            if self._pit_seen.get(car, 0.0) > self.red_since:
                del self.red_laps[car]   # (it came into the pit lane after the red flag: obeyed)
            elif car in self.red_near:
                self.red_near.discard(car)   # (it was about to cross the line when the red came: that crossing is not a lap it could come in)
            else:
                self.red_laps[car] -= 1
                if self.red_laps[car] <= 0:
                    del self.red_laps[car]
                    self.meatball.pop(guid, None)
                    self._disqualify(car, guid, self.flag_modes.get("red") == "live" and "red" not in self.auto_off)   # (the red flag is a fact: the whole field must stop; the laps to come in are over: disqualified, no black flag in between)
        if in_pit_lap:
            return
        if guid in self.meatball:
            self.meatball[guid]["laps"] -= 1
            if self.meatball[guid]["laps"] <= 0:
                del self.meatball[guid]
                self._unrepaired(car, guid)
        elif guid in self.black:
            self.black[guid]["laps"] -= 1
            if self.black[guid]["laps"] <= 0:
                del self.black[guid]
                self.conduct[guid] = 0; self.bw_shown.discard(guid)
                self._disqualify(car, guid, live)

    def _unrepaired(self, car: int, guid: str) -> None:
        """The orange disc was not obeyed (the damaged car did not come into the pits in time): a DRIVE-THROUGH, not the black flag. Passing through the pit lane serves it, so stopping to repair does too."""
        live = self.flag_modes.get("meatball") == "live" and "meatball" not in self.auto_off
        self.audit("flag_offence", flag="meatball", car=car, driver=guid, step="dt", executed=live)
        if not live:
            return
        self._dt_due(car, "meatball", VIOLATION_LAPS, 10)   # (10 s on the result if never served, like any flag's unserved drive-through)
        self.flag_new.append({"msg": "offence", "kind": "meatball", "car": car, "seq": 1, "step": 0, "laps": VIOLATION_LAPS})
        self.conduct_add(guid, car)

    def drop_red(self, car: int) -> None:
        """A car left the server under a red flag: it owes nothing (a driver who connects again is not penalised for the laps he was not there)."""
        with _lock:
            self.red_laps.pop(car, None)
            self.red_near.discard(car)
            self.damage.pop(car, None)   # (the slot may be somebody else's now: the next driver does not inherit the damage of the last one, not for the orange disc nor for a wreck)
            self._pitspeed_at.pop(car, None); self._pitspeed_lap.pop(car, None); self._laps_of.pop(car, None)   # (the slot may be somebody else's now: his first pit-lane offence is not forgiven by the one before)
            self._visit_start.pop(car, None); self._visit_stopped.discard(car); self.pit_last_ms.pop(car, None)   # (nor does he inherit a pit-lane visit, a stop in it, or its time)
            self._hub_seen.pop(car, None)   # (nor a hub that went silent: the next driver of the slot is judged as a car whose hub was never heard, until it speaks)
            # nor a drive-through or a stop and go of the one who left: they are CAR-keyed (what the hubs read, what a pit pass serves), and the next driver of the slot must not see them or serve them for him.
            # What they owed stays in the due ledgers (keyed by driver): it is NOT marked served, so it is paid as time on the result, like any drive-through nobody served.
            if any(p["car_id"] == car for p in self.penalties):
                for p in self.penalties:
                    if p["car_id"] == car:
                        self._pen_at.pop(p["id"], None)
                self.penalties = [p for p in self.penalties if p["car_id"] != car]
                self._bump()
            for book in (self.dt_open, self.flag_dt_open, self.drs_dt_open):
                for key in [k for k, (c, _) in book.items() if c == car]:
                    del book[key]
                    self._manual_dt_keys.discard(key)
            self.stopgos.pop(car, None)

    def _disqualify(self, car: int, guid: str, live: bool) -> None:
        """The black flag was not obeyed: the driver is disqualified from the race (a `FlagDue` of kind black; the result turns it into a `dsq` penalty). Only when the black flag is live."""
        if not live:
            self.audit("flag_offence", flag="black", car=car, driver=guid, step="dsq", executed=False)
            return
        if not self._is_race():   # practice / qualifying: a notice only; a due would turn into a disqualification on the race result of the same event
            self.audit("flag_offence", flag="black", car=car, driver=guid, step="dsq", executed=True, persistence="live_only")
            self.flag_new.append({"msg": "offence", "kind": "black", "car": car, "seq": 1, "step": "dsq", "laps": 0})
            self._bump()
            return
        self.disqualified.add(guid)
        n = self.flag_count.get((guid, "black"), 0) + 1
        key = (self.server_id, self.cuts_session_key, guid, "black", n)
        if len(_flag_dues_pending) >= MAX_FLAG_DUES_PENDING:
            log.error("flags: pending ledger full; disqualification not written on the result: car %s", car)
            self.flag_new.append({"msg": "offence", "kind": "black", "car": car, "seq": n, "step": "dsq", "laps": 0})   # (he is still told and kicked: only the result line is missing)
            self._bump()
            return
        self.flag_count[(guid, "black")] = n
        _flag_dues_pending[key] = dict(server_id=self.server_id, session_key=self.cuts_session_key, driver_guid=guid, kind="black", seq=n, seconds=0, ts=time.time())   # (0 s = the disqualification)
        self.audit("flag_offence", flag="black", car=car, driver=guid, seq=n, step="dsq", executed=True)
        self.flag_new.append({"msg": "offence", "kind": "black", "car": car, "seq": n, "step": "dsq", "laps": 0})
        self._bump()

    def damage_report(self, car: int, level: int, now: float) -> None:
        """The driver's own game says how damaged its car is (0-100 %): client evidence for the orange disc. A repaired car (back under the level) loses the disc at once."""
        with _lock:
            if car == self.pace_car:
                return
            self.damage[car] = (max(0, min(100, level)), now)

    def take_flag_messages(self) -> list[dict]:
        with _lock:
            out, self.flag_new = self.flag_new, []
            return out

    def set_red(self, on: bool, now: float | None = None, field=None) -> None:
        """The director shows (or withdraws) the red flag: every car must come into the pit lane before it completes `laps` more lap(s), or it gets the black flag. With the field it also takes the F1
        reference (`red_reference`): the restart order and lap come from the last line the whole lead lap had crossed, not from where each car was caught; a car within 5 % of the line is excused its next crossing."""
        with _lock:
            if on and self.red_since is not None:
                return   # (already red: a second press must not replace the reference with the order of the pit lane)
            self.red_since = (self.clock.time() if now is None else now) if on else None
            self.red_laps = {c: self._rule("red")["laps"] for c in self.audit_guids if c != self.pace_car} if on else {}
            self.red_near = set()
            if on:
                self.red_ref, self._red_id = None, next(_vsc_ids)   # (withdrawing the red keeps the reference: the restart behind the pace car needs it; the next green ends it)
            if on and field is not None and (self.session_ref or {}).get("session_type") == RACE_TYPE:
                prog = {c: p for c, p in field.snapshot().items() if c != self.pace_car}   # (the copy that is safe from a request thread; `samples()` is for the event loop)
                self.red_ref = red_reference(prog, self.lap_times)
                self.red_near = {c for c, p in prog.items() if p % 1.0 >= 0.95}   # (on the grid the progress is negative: -0.02 is 0.98 of the lap, behind the line)
            self.audit("red_flag", on=on, executed=True, ref=self.red_ref)
            self._bump()

    def _flag_judges(self, samples: dict, speeds: dict[int, float], mono: float, now: float, racing: bool, in_pit: set) -> None:
        """The orange disc: a car whose own game reports `damage_pct` % damage or more (and, with `use_speed`, one crawling far below the cars around it) must come into the pits; see `_flags_lap` for what follows."""
        pc = self.pace_car
        rule = self._rule("meatball")
        mode = self.flag_modes.get("meatball", "live")
        if not (racing and mode != "off" and "meatball" not in self.auto_off):
            return
        wanted: dict[int, str] = {}   # car -> why
        for c, (level, at) in list(self.damage.items()):
            if now - at > DAMAGE_FRESH_S:
                del self.damage[c]   # (a stale report is no report: a hub that went quiet does not keep a disc on)
            elif level >= rule["damage_pct"] and c != pc and c not in in_pit:
                wanted[c] = "damage"
        if rule["use_speed"]:
            moving = sorted(v for c, v in speeds.items() if c != pc and c not in in_pit and v >= 30.0)
            ref = moving[len(moving) // 2] if len(moving) >= 3 else None
            for c, v in speeds.items():
                if c == pc or c in in_pit or ref is None or not (5.0 < v < ref * rule["slow_pct"] / 100.0):
                    self._slow_since.pop(c, None)
                    continue
                if mono - self._slow_since.setdefault(c, mono) >= rule["sustained_s"]:
                    wanted.setdefault(c, "slow")
            for c in [c for c in self._slow_since if c not in speeds]:
                del self._slow_since[c]
        for c, why in wanted.items():
            guid = str(self.audit_guids.get(c) or "")
            if guid and guid not in self.meatball and guid not in self.black:
                self.meatball[guid] = {"car": c, "laps": rule["pit_laps"], "since": self.clock.time()}
                self.flag_new.append({"msg": "meatball", "car": c, "laps": rule["pit_laps"]})
                self.audit("meatball_flag", car=c, driver=guid, why=why, damage=self.damage.get(c, (None,))[0], executed=mode == "live")
                self._bump()

    @fieldrec.capture(_lock)
    def yellow_tick(self, samples: dict, speeds: dict[int, float], mono: float, now: float) -> None:
        """No overtaking under a plain yellow (the judge of the VSC/FCY, its own instance): whoever passes owes the place for `window_s` s or commits an offence of the `yellow` rule. Not under a NASCAR caution (it has its own)."""
        with _lock:
            rule = self._rule("yellow")
            mode = self.flag_modes.get("yellow", "live")
            yellow = self.flag == "yellow"
            if yellow and not self._was_yellow:
                self._yellow_id += 1
            self._was_yellow = yellow
            active = yellow and mode != "off" and "yellow" not in self.auto_off and not self.caution and not self.nascar and self._sanctioned()
            self.yellowjudge.window_s = float(rule["window_s"])
            pc = self.pace_car
            if self.formation and not self._formation_moving:   # (2026-12-16: the pole car was told it had passed two cars behind it, 4 s after the launch)
                field = sorted(v for c, v in speeds.items() if c != pc)
                self._formation_moving = bool(field) and field[len(field) // 2] > 30.0
                active = active and self._formation_moving
            in_pit = {car for car, t in self._pit_seen.items() if now - t < PIT_EXEMPT_FOR} | self.boxed   # (standing in a pit box: not judged)
            for e in self.yellowjudge.step(mono, self._yellow_id, active, {c: s for c, s in samples.items() if c != pc}, {c: v for c, v in speeds.items() if c != pc}, in_pit):
                if e[0] == "open":
                    self.flag_new.append({"msg": "yellow_open", "car": e[1], "passed": list(e[2]), "seconds": e[3], "live": mode == "live"})
                elif e[0] == "cleared":
                    self.flag_new.append({"msg": "yellow_cleared", "car": e[1], "live": mode == "live"})
                else:
                    self.audit("no_pass", decision={"kind": "yellow_due", "car": e[1], "evidence": next((x["evidence"] for x in reversed(self.yellowjudge.log) if x["car"] == e[1]), None)}, executed=mode == "live")
                    if mode == "live":
                        self._flag_sanction("yellow", e[1], rule, now)

    def auto_for(self, slot: int, generation: int, mono: float, fresh_modes: dict | None = None, model: str | None = None) -> dict | None:
        """What this driver's screen may show now: the automatic flags (blue / danger: only the types set to `live` in the monitor's reading AND in `fresh_modes`, the one the request has just made, and not
        killed by the director, only under green or white, and only from a look of the last AUTO_MAX_AGE_S: a stalled monitor must not leave a flag on a screen) and, in a delta VSC, `vsc`: the frozen
        minimum times of his model for the screen to compute his delta. None when there is nothing."""
        with _lock:
            vsc = self.delta_block(model)
            live = {k for k, v in self.flag_modes.items() if v == "live" and k not in self.auto_off and (fresh_modes is None or fresh_modes.get(k) == "live")}
            res = None
            if live and self.flag in ("green", "white") and self.autoflags.last is not None and mono - self.autoflags.last <= AUTO_MAX_AGE_S:
                res = self.autoflags.for_slot(slot, generation, mono, live)
                if res and res.get("blue") and "blue" in live and self._blue_rule()["ladder"]:   # the counter next to the flag: seconds left to let him through, offences so far, the step of the next one
                    rule, k = self._blue_rule(), (slot, res["blue"]["by"])
                    guid = str(self.audit_guids.get(slot) or "")
                    n = self.flag_count.get((guid, "blue"), 0)
                    ladder = rule["ladder"]
                    left, unit = self._blue_left(k, rule, mono)
                    res["blue"].update(left_s=math.ceil(left), n=n, step=ladder[min(n, len(ladder) - 1)], ignored=k in self.blue_ignored)
                    if unit != "s":
                        res["blue"]["unit"] = unit
            extra = self._personal_flags(slot, fresh_modes)
            if extra:
                res = {**(res or {"blue": None, "danger": None, "age_ms": 0, "session": self.autoflags.uid}), **extra}
            if vsc is not None:
                res = {**(res or {"blue": None, "danger": None, "age_ms": 0, "session": self.autoflags.uid}), "vsc": vsc}
            return res

    def _personal_flags(self, slot: int, fresh_modes: dict | None) -> dict:
        """The flags this driver has that no detector of the field draws: the black-and-white and the black one (conduct), the orange disc (a crawling car), the red one (go to the pits). Each only while its rule is `live`."""
        def live(k: str) -> bool:
            return self.flag_modes.get(k) == "live" and k not in self.auto_off and (fresh_modes is None or fresh_modes.get(k) == "live")
        out: dict = {}
        guid = str(self.audit_guids.get(slot) or "")
        if guid and live("black"):
            if guid in self.black:
                out["black"] = {"laps": self.black[guid]["laps"]}
            elif guid in self.bw_shown:
                out["bw"] = {"n": self.conduct.get(guid, 0)}
        if guid and live("meatball") and guid in self.meatball:
            out["meatball"] = {"laps": self.meatball[guid]["laps"]}
        if self.red_since is not None and live("red") and slot != self.pace_car and guid not in self.black:
            out["red"] = {"laps": self.red_laps.get(slot, 0), "pit": self._pit_seen.get(slot, 0.0) > self.red_since}
        return out

    def auto_live(self, fresh_modes: dict | None = None) -> list[str]:
        """The types a screen may be shown now: the hub asks every second when this is not empty and rarely otherwise (`vsc`: a delta VSC/FCY is running)."""
        with _lock:
            out = sorted(k for k, v in self.flag_modes.items() if v == "live" and k not in self.auto_off and (fresh_modes is None or fresh_modes.get(k) == "live"))
            return out + ["vsc"] if self.flag in SLOWING and self.vsc_mode == "delta" else out

    def judging_continuously(self) -> bool:
        """Whether the judge penalises now: not while the kill switch `pace` is on (the judge only logs)."""
        return "pace" not in self.auto_off

    def _is_race(self) -> bool:
        return (self.session_ref or {}).get("session_type") == RACE_TYPE

    def _sanctioned(self) -> bool:
        """Practice, qualifying and race: the rules sanction in every session. Outside a race the sanction is only LIVE (a drive-through and the conduct that leads to the black flag): nothing is queued for a result."""
        return (self.session_ref or {}).get("session_type") in (1, 2, RACE_TYPE)

    def _queue_neutral_due(self, car: int, generation: int, kind: str, level: int, seconds: int, now: float, reason: str) -> None:
        """A time penalty of a VSC / FCY that waits for the result of the race (app/stewards/auto.py `neutral_penalties`): queued here, written to the database by the monitor (retained across session changes)."""
        key = (getattr(self, "server_id", 0), self.vsc_id, car, generation, level)
        with _lock:
            if key not in _neutral_dues_pending and len(_neutral_dues_pending) < MAX_NEUTRAL_DUES_PENDING:
                _neutral_dues_pending[key] = {"server_id": key[0], "flag_id": self.vsc_id, "car": car, "generation": generation, "level": level, "kind": kind, "seconds": seconds, "ts": now, "reason": reason}

    def _fcy_green_dues(self, now: float) -> None:
        """An FCY is over (green): every car whose delta over the whole flag (its total, without the credit limit) is still under -tol gets the severe penalty, the second level after the drive-through of the flag
        (the judged delta never lies above the total, so such a car was already penalised in the flag: the check is about whether the offence stands at the end; whoever recovered by slowing down is spared)."""
        severe_s = self.vsc_penalty.get("severe_s", 0)
        if severe_s <= 0 or not self._is_race() or not self.judging_continuously() or self.vsc_mode != "delta":
            return
        for car, (generation, real) in self.pacedelta.totals(self.vsc_id).items():
            if real < -self.pacedelta.tol_s:
                self._queue_neutral_due(car, generation, "fcy", 0, severe_s, now, f"FCY: ritmo no respetado ({abs(real):.2f} s de ventaja) al volver a verde")

    @fieldrec.capture(_lock)
    def pace_tick(self, samples: dict, speeds: dict[int, float], mono: float, now: float, models: dict[int, str] | None = None) -> list[dict]:
        """One look at the pace of a VSC / FCY. Two judges share it: the DELTA judge (app/live/sectors.py) for the cars of a delta VSC whose model has a reference lap, the FIXED-pace judge
        (app/live/pacejudge.py) for every other car. The sector clock and the reference laps are also fed here, in green. A breach is listed as a violation and gets the flag's penalty, once; with
        the kill switch `pace` on it is only logged. `mono`: the clock of the field's samples; `now`: the wall clock; `models`: car -> car model.
        -> the new breaches [{car, generation, kind: pace|delta, speed_kmh, ...}] (the caller announces them)."""
        with _lock:
            models = models or {}
            pc = self.pace_car
            in_pit = {car for car, t in self._pit_seen.items() if now - t < PIT_EXEMPT_FOR} | self.boxed   # (standing in a pit box: not judged)
            stype = (self.session_ref or {}).get("session_type")
            green = stype in (1, 2, 3) and self.flag in ("green", "white")   # practice, qualifying or race (ACSP 1/2/3): an unknown session type never teaches a reference lap
            delta_on = self.flag in SLOWING and self.vsc_mode == "delta"
            punish_from = mono - (now - self.grace_end)   # the end of the grace on the clock of the samples (a crossing is judged by when it happened, not by when its packet was processed)
            if delta_on and self._since is None:
                self._since = mono - (now - self.vsc_start)   # the instant the VSC was deployed, on the clock of the samples: latched, a later change of the wall clock does not move it
            since = self._since if self._since is not None else float("inf")
            found: list[dict] = []
            for car in [c for c in self._seen if c not in samples]:   # gone: its slot may be somebody else's
                del self._seen[car]; self.sectorclock.forget(car); self.reflaps.forget(car)
            for car, s in samples.items():
                if car == pc or s.stamp <= self._seen.get(car, float("-inf")):
                    continue
                self._seen[car] = s.stamp
                events = self.sectorclock.observe(car, s.progress, s.stamp, s.epoch, s.generation)
                if green:
                    self.reflaps.feed(car, models.get(car), events, car in in_pit)
                else:
                    self.reflaps.forget(car)   # (a lap that was running when the green went away is not a reference: its partial times are dropped)
                prof = self.vsc_profiles.get(models.get(car)) if self.vsc_mode == "delta" else None   # (a model with a reference lap: its sectors; any other car: its speed, below)
                if prof is not None:
                    for d in self.deltajudge.feed(mono, self.vsc_id, delta_on, since, car, s.generation, prof, events, car in in_pit, self.vsc_penalty.get("warnings"), punish_from):
                        found.append({**d, "kind": "delta", "speed_kmh": round(speeds.get(car) or 0)})
            active = self.flag in SLOWING and bool(self.pace_kmh)   # (the speed delta runs from the deployment too: only the punishment waits for the grace, `punish_from`)
            # every car is judged by a delta: by sectors when its model has a reference lap, else by its own speed against a virtual car at the limit
            nolap = {c: s for c, s in samples.items() if c != pc and self.vsc_profiles.get(models.get(c)) is None}   # (a car whose model has no reference lap is judged by its speed against a virtual car at the flag's pace: in a VSC too, so every car is judged and what its screen shows is what counts -- 2026-11-29, owner)
            found += [{**d, "kind": "delta"} for d in self.pacedelta.step(mono, self.vsc_id, active, self.pace_kmh or 0, self.tolerance_kmh, nolap, {c: v for c, v in speeds.items() if c in nolap}, in_pit, punish_from, self.vsc_penalty.get("warnings"))]
            for t in self.deltajudge.take_trail():
                self.audit("delta_sector", flag=self.flag, vsc=self.vsc_id, executed=False, **t)   # (one flat event per sector a car finished, with the delta the judge held: a list would be cut by raceaudit's 32 items / 256 nodes)
            blind = [d for d in found if self.hub_blind(d["car"], now)]
            for d in blind:
                self.audit("pace_hub_blind", flag=self.flag, car=d["car"], driver=str(self.audit_guids.get(d["car"]) or ""), executed=False)
            found = [d for d in found if d not in blind]   # (a car whose hub was silent before the deployment never saw the flag: logged, not punished)
            if not found:
                return found
            applied, pen, flag = self.judging_continuously(), dict(self.vsc_penalty), self.flag   # (taken here, under the lock: what the caller announces is what was done)
            severe = [d for d in found if d.get("level") == 2]   # (the second level of a VSC by sectors: not a drive-through, seconds on the result)
            found = [{**d, "applied": applied and (d["car"], d["generation"]) not in self._pen_cars, "pen": pen, "flag": flag} for d in found if d.get("level") != 2]
            if applied:
                for d in [d for d in found if d["applied"]]:
                    self._pen_cars.add((d["car"], d["generation"]))
                    self.violations.append({"car_id": d["car"], "speed_kmh": d["speed_kmh"]})
                    if pen["kind"] == "pits":
                        self._dt_due(d["car"], "neutral_dt", pen["laps"], pen.get("severe_s") or 10)
                self._bump()
            for d in severe:
                key = (d["car"], d["generation"])
                sd = {**d, "pen": pen, "flag": flag, "applied": False}
                if applied and key not in self._sev_cars and pen.get("severe_s", 0) > 0 and self._is_race():
                    self._sev_cars.add(key)
                    self._queue_neutral_due(d["car"], d["generation"], "vsc", 2, pen["severe_s"], now, f"VSC: sectores en rojo tras {pen.get('warnings', WARN_DEFAULT)} avisos (delta {d['delta_s']:+.2f} s)")
                    sd["applied"] = True
                    self._bump()
                found.append(sd)
            for decision in found:
                self.audit("pace_judge", decision=decision, limit=(self.pace_kmh or 0) + self.tolerance_kmh, executed=decision["applied"])
            return found

    @fieldrec.capture(_lock)
    def pass_tick(self, samples: dict, speeds: dict[int, float], mono: float, now: float) -> list[dict]:
        """One look at the overtaking of a VSC / FCY whose grace is over (app/live/nopass.py). -> [{kind: pass_open | pass_cleared | pass_due, car, applied, flag, ...}] for the caller to announce; `applied` is False
        with the director's kill switch `pass` (the judge only logs). A `pass_due` lists the violation and gives the flag's penalty (the drive-through), once per car and flag."""
        with _lock:
            slowing = self.flag in SLOWING and bool(self.pace_kmh) and now >= self.grace_end
            hold = self.caution is not None and self.caution.keep_frozen and self.flag in CAUTION   # the restart of a red flag behind the pace car: the grid order holds
            active = slowing or hold
            pc = self.pace_car
            in_pit = {car for car, t in self._pit_seen.items() if now - t < PIT_EXEMPT_FOR} | self.boxed   # (standing in a pit box: not judged)
            events = self.passjudge.step(mono, self.vsc_id if slowing or not hold else self._red_id, active, {c: s for c, s in samples.items() if c != pc}, {c: v for c, v in speeds.items() if c != pc}, in_pit)
            if not events:
                return []
            applied, pen, flag = "pass" not in self.auto_off, dict(self.vsc_penalty) if slowing else {"kind": "none", "laps": 0}, self.flag   # (a pass in the restart goes to the director's list: no penalty by itself)
            out: list[dict] = []
            for e in events:
                base = {"car": e[1], "applied": applied, "flag": flag, "pen": pen}
                if e[0] == "open":
                    out.append({**base, "kind": "pass_open", "passed": e[2], "seconds": e[3]})
                elif e[0] == "cleared":
                    out.append({**base, "kind": "pass_cleared"})
                else:
                    fresh = applied and (e[1], e[2]) not in self._pen_cars   # (the pace judge may have penalised him already in this flag)
                    out.append({**base, "kind": "pass_due", "generation": e[2], "applied": fresh})
                    if fresh:
                        self._pen_cars.add((e[1], e[2]))
                        self.violations.append({"car_id": e[1], "speed_kmh": 0, "kind": "pass"})
                        if pen["kind"] == "pits":
                            self._dt_due(e[1], "neutral_dt", pen["laps"], pen.get("severe_s") or 10)
            if applied:
                self._bump()
            for decision in out:
                self.audit("no_pass", decision=decision, executed=decision["applied"])
            return out

    def delta_block(self, model: str | None) -> dict | None:
        """What a screen of a car of this model needs to show the delta of the VSC/FCY being run: the frozen minimum ms per sector (a model with a reference lap) or the pace and its tolerance (any other car), and the judge numbers. None if this is not a delta flag."""
        with _lock:
            if self.flag not in SLOWING or self.vsc_mode != "delta":
                return None
            base = {"mode": "delta", "tol": self.deltajudge.tol_s, "credit": self.deltajudge.credit_s, "id": self.vsc_id, "need": self.vsc_penalty.get("warnings", WARN_DEFAULT)}
            prof = self.vsc_profiles.get(model)
            if prof is not None:
                avg = round(self.reflaps.track_m / (sum(prof) / 1000.0) * 3.6) if self.reflaps.track_m and sum(prof) > 0 else None   # the average km/h of the minimum lap: a hint for the banner (a lap average: the slow sectors ask for far less)
                return {**base, "min_ms": list(prof), **({"avg_kmh": avg} if avg else {})}
            return {**base, "pace_kmh": self.pace_kmh or 0, "band_kmh": self.tolerance_kmh}   # (no reference lap: a virtual car at the pace, by the car's own speed; the tolerance is a dead band)

    @fieldrec.capture(_lock)
    def set_pace_config(self, tolerance_kmh: int | None = None, penalty: dict | None = None) -> None:
        """The director changes the tolerance and / or the penalty of the VSC / FCY being run, from now on (whoever was judged already keeps what he got)."""
        with _lock:
            if self.flag not in SLOWING:
                raise ValueError("there is no VSC or FCY running")
            if tolerance_kmh is not None and not 0 <= tolerance_kmh <= TOL_MAX:
                raise ValueError(f"the tolerance is between 0 and {TOL_MAX} km/h")
            clean = self._clean_penalty(penalty) if penalty is not None else None
            if tolerance_kmh is not None:
                self.tolerance_kmh = tolerance_kmh
            if clean is not None:
                self.vsc_penalty = clean
            self._bump()

    def autoflags_view(self) -> dict:
        with _lock:
            return {**self.autoflags.view(), "pace": [], "delta": sorted([*self.deltajudge.log, *self.pacedelta.log], key=lambda x: x["t"])[-30:], "auto_off": sorted(self.auto_off),
                    "vsc_mode": self.vsc_mode, "vsc_fallback": self.vsc_fallback, "ref_models": sorted(self.reflaps.best), "judges": self.judges_view()}

    def judges_view(self) -> dict:
        """What the director's «Jueces automáticos» strip shows: are the race judges looking yet, who stands in a pit box, and how far the timed green of a VSC / FCY is."""
        mono, now = self.clock.monotonic(), self.clock.time()
        race = (self.session_ref or {}).get("session_type") == RACE_TYPE
        return {"race": race, "armed": race and self.race_started(now) and not self.formation,
                "starts_in_s": round(self.race_t0 + self.neutralization_rule.get("arm_after_start_s", 3) - now) if race and self.race_t0 and not self.race_started(now) else None,
                "boxed": sorted(self.boxed), "mode": self.neutralization_rule.get("mode", "off"),
                "clear_s": round(mono - self._green_clear_since) if self.flag in SLOWING and self._green_clear_since is not None else None,
                "green_in_s": max(0, round(self._green_go_at - mono)) if self.flag in SLOWING and self._green_go_at is not None else None,
                "handoff": self._green_warned}

    @fieldrec.capture(_lock)
    def give_back_tick(self, progress: dict[int, float], speeds: dict[int, float], now: float) -> list[tuple]:
        """One look at the advantage gained off the track. -> the events of app/live/giveback.py (open / cleared / due); [] and nothing kept when this is not a race with the rule on."""
        with _lock:
            if not (self.gb_rule and (self.session_ref or {}).get("session_type") == RACE_TYPE):
                if self.giveback:
                    self.giveback.clear()
                    self.giveback = None
                self.gb_owner.clear()
                return []
            if self.giveback is None:
                self.giveback = GiveBack(self.gb_rule["window_s"])
            self.giveback.window_s = self.gb_rule["window_s"]
            exempt = {car for car, t in self._pit_seen.items() if now - t < PIT_RECENT}
            progress = self.without_pace_car(progress)
            events = self.giveback.step(now, progress, {c: v for c, v in speeds.items() if c in progress}, exempt, caution=self.flag in CAUTION)
            if events:
                self.audit("give_back", events=events, rule=self.gb_rule, thresholds=raceaudit.thresholds(giveback_rules), executed=True)
                self._bump()
            return events

    @fieldrec.capture(_lock)
    def give_back_forgive(self, ob_id: int) -> bool:
        with _lock:
            ok = bool(self.giveback and self.giveback.forgive(ob_id))
            self.gb_owner.pop(ob_id, None)
            if ok:
                self.audit("give_back_forgiven", obligation_id=ob_id, executed=True)
                self._bump()
            return ok

    def give_back_peek(self, ob_id: int) -> dict | None:
        """A copy of an open obligation ({id, car, creditors}) without closing it."""
        with _lock:
            ob = next((o for o in (self.giveback._open.values() if self.giveback else ()) if o["id"] == ob_id), None)
            return {"id": ob["id"], "car": ob["car"], "creditors": sorted(ob["creditors"])} if ob else None

    @fieldrec.capture(_lock)
    def give_back_due_now(self, ob_id: int) -> dict | None:
        """The director sanctions an open obligation: closed and returned (None when it was not open); `give_back_restore` puts it back if its penalty cannot be written."""
        with _lock:
            ob = self.giveback.due_now(ob_id) if self.giveback else None
            if ob:
                self._bump()
                self.audit("give_back_due_manual", obligation=ob, executed=True)
            return ob

    @fieldrec.capture(_lock)
    def give_back_restore(self, ob: dict) -> None:
        with _lock:
            if self.giveback:
                self.giveback.restore(ob)
                self.audit("give_back_restored", obligation=ob, executed=True)
                self._bump()

    @fieldrec.capture(_lock)
    def give_back_report(self, car: int, now: float, ms: int, lap: int, spline: float) -> None:
        """An excursion off the track that the driver's own game reported (stewards/report)."""
        with _lock:
            if self.giveback and car != self.pace_car:
                self.giveback.report(car, now, ms, lap, spline)
                self.audit("give_back_excursion", car=car, ms=ms, lap=lap, spline=spline, executed=True)

    def _seat(self, car: int, guid: str) -> None:
        """`guid` is in `car`. In a shared car the sanctions are the CAR's: what the previous driver carried (offences, conduct, flags, cuts) moves to who sits in it now. Under the lock."""
        old, self._seats[car] = self._seats.get(car), guid
        if car not in self.shared_cars or not old or old == guid:
            return
        for book in (self.conduct, self.black, self.meatball, self.cuts_totals, self.cuts_emitted, self.cuts_at):
            if old in book:
                book[guid] = book.pop(old)
        for key in [k for k in self.flag_count if k[0] == old]:
            self.flag_count[(guid, key[1])] = self.flag_count.pop(key)
        if old in self.bw_shown:
            self.bw_shown.remove(old)
            self.bw_shown.add(guid)
        if old in self.disqualified:   # (stays on the old one too: neither comes back in that car)
            self.disqualified.add(guid)
        if self.cuts_owners.get(car) == old:
            self.cuts_owners[car] = guid

    @property
    def audit_guids(self) -> dict:
        return self._audit_guids

    @audit_guids.setter
    def audit_guids(self, guids: dict) -> None:
        with _lock:
            self._audit_guids = guids
            for car, guid in guids.items():
                if guid:
                    self._seat(car, str(guid))

    def add_cuts(self, car: int, n: int, from_client: bool, rule: dict | None = None, driver_guid: str = "") -> None:
        """CSP excursions count live; practice/qualifying return before race ladder reconciliation."""
        with _lock:
            if car == self.pace_car:
                return
            session = self.session_ref if isinstance(self.session_ref, dict) else {}
            if session.get("session_type") not in (1, 2, RACE_TYPE) or (self.server_id and cuts_off_peek(self.server_id, session.get("session_type"))):   # (a session that has the cuts off counts none)
                return
            if driver_guid:
                self._seat(car, driver_guid)
                client, server = self.cuts_totals.get(driver_guid, (0, 0))
                if rule and rule.get("ladder") and self.cuts_owners.get(car) in (None, driver_guid):
                    # Recover counts received before identity/rules were available.
                    client = max(client, self.cuts_client.get(car, 0))
                    server = max(server, self.cuts_server.get(car, 0))
                self.cuts_owners[car] = driver_guid
                self.cuts_totals[driver_guid] = (client + n, server) if from_client else (client, server + n)
                if n > 0:
                    self.cuts_at[driver_guid] = time.time()
            book = self.cuts_client if from_client else self.cuts_server
            if rule and rule.get("ladder") and driver_guid:
                # Slot changes must not transfer cuts or rounds to another driver.
                self.cuts_client[car], self.cuts_server[car] = self.cuts_totals[driver_guid]
            else:
                book[car] = book.get(car, 0) + n
            if rule and rule.get("ladder") and driver_guid and session.get("session_type") == RACE_TYPE:   # practice and qualifying: the cut only invalidates the lap (counted above, never a round); only a race runs the ladder
                size, ladder = rule["max"] + 1, rule["ladder"]
                total = max(self.cuts_client.get(car, 0), self.cuts_server.get(car, 0))
                for round_no in range(self.cuts_emitted.get(driver_guid, 0) + 1, total // size + 1):
                    step = ladder[min(round_no - 1, len(ladder) - 1)]
                    kind_s, val = decode_step(step, CUT_DT_LAPS)
                    row = dict(server_id=self.server_id, session_key=self.cuts_session_key,
                               driver_guid=driver_guid, round=round_no,
                               seconds=val if kind_s == "time" else 0, ts=self.cuts_at.get(driver_guid, time.time()))   # (0 = not seconds: a drive-through or a stop and go, charged dt_fixed_s if never served)
                    live_only = getattr(rule, "live_only", False) or not self._is_race()   # (practice / qualifying: the same ladder, only live: nothing is queued for a result)
                    if not live_only and len(_cut_dues_pending) >= MAX_CUT_DUES_PENDING:
                        log.error("cuts: pending ledger full; round could not be queued: %s", row)
                        continue
                    key = (self.server_id, self.cuts_session_key, driver_guid, round_no)
                    if not live_only:
                        _cut_dues_pending[key] = row
                    self.cuts_emitted[driver_guid] = round_no
                    self.conduct_add(driver_guid, car)
                    if kind_s == "dt":   # a drive-through step: one penalty per car at a time (a single pit pass serves them all)
                        if not any(c == car for c, _ in self.dt_open.values()):
                            self.add_penalty(car, val)
                        self.dt_open[key] = (car, self.clock.time())
                        if live_only:
                            self._manual_dt_keys.add(key)
                    elif kind_s == "stopgo":
                        self.add_stopgo(car, val, None if live_only else ("cut", key), merge=True)
                    # Manual sessions only execute zero-second (DT) steps live;
                    # positive seconds are counter-only and never reach results.
                    self.audit("cuts_due", due=row, step=step, executed=True, persistence="live_only" if live_only else "pending")
            if n > 0:
                self.audit("cuts", car=car, count=book[car], added=n, from_client=from_client, executed=True)
                self._bump()

    def drs_tick(self, rule: dict | None, now: float, laps: int, signal: float | None) -> None:
        """The DRS state of a session: `rule` is the cached rule (None = off), `laps` the leader's completed laps, `signal` the weather's wetness 0..1 (None = unknown). Event loop, no database.
        A race has all of it (start laps, restart laps, flags, rain). Practice and qualifying only the rain (`rain_disables`): DRS closes on a wet track and nothing else closes it; using it then is no penalty but an invalid lap (`drs_closed`)."""
        with _lock:
            stype = (self.session_ref or {}).get("session_type")
            if rule and stype in (1, 2):
                rule = type(rule)({**rule, "start_laps_off": 0, "restart_laps_off": 0}) if rule.get("rain_disables") else None
            if not rule or stype not in (1, 2, RACE_TYPE):
                if self.drs:
                    self.drs = None
                    self._bump()
                return
            if self.drs is None:
                self.drs = Drs(rule)
                self._bump()
            elif self.drs.rule != rule:
                self.drs.rule = rule   # (the rule changed mid-session: the periods, the restart count and who was already sanctioned stay; the next step applies the new numbers)
            if self.drs.step(now, laps, stype != RACE_TYPE or self.flag in ("green", "white"), signal):   # (outside a race no flag closes it)
                self._bump()
                self.audit("drs", state=self.drs.view(), window=self.drs.window, executed=True)

    def drs_closed(self, car: int, now: float) -> bool:
        """Practice / qualifying: the hub of `car` saw it using DRS. True when DRS is closed now (outside the grace the hub needs to learn it), so the lap is invalid. Nothing is queued: no drive-through, no due, no conduct."""
        with _lock:
            return bool(self.drs and car != self.pace_car and not self.drs.on and now - self.drs.off_since >= GRACE_S)

    def drs_use(self, car: int, guid: str, now: float) -> dict | None:
        """The hub of `car` saw it using DRS. None when nothing is owed (DRS is on, inside the grace, already sanctioned in this period, the pace car, no rule). Otherwise a drive-through is queued (one per car at a time:
        a single pit pass serves all) and the offence is written down as a `DrsDue` (`unserved_s` seconds on the result if nobody serves it; a manual session keeps it live only). The caller tells the driver."""
        with _lock:
            if not self.drs or car == self.pace_car or not self.drs.used(guid or f"car{car}", now):
                return None
            rule, why, window = self.drs.rule, self.drs.why, self.drs.window
            if guid and not getattr(rule, "live_only", False) and len(_drs_dues_pending) >= MAX_DRS_DUES_PENDING:   # (nowhere to write it down: no sanction for what could not be recorded)
                log.error("drs: pending ledger full; offence dropped: car %s", car)
                return None
            if not any(c == car for c, _ in self.dt_open.values()) and not any(c == car for c, _ in self.drs_dt_open.values()) and not any(p["car_id"] == car for p in self.penalties):
                self.add_penalty(car, CUT_DT_LAPS)
            if guid and not getattr(rule, "live_only", False):
                key = (self.server_id, self.cuts_session_key, guid, window)
                _drs_dues_pending[key] = dict(server_id=self.server_id, session_key=self.cuts_session_key, driver_guid=guid, period=window, seconds=rule["unserved_s"], ts=time.time())
                self.drs_dt_open[key] = (car, self.clock.time())
            self.audit("drs_use", car=car, driver=guid, window=window, why=why, penalty="dt", executed=True)
            if guid:
                self.conduct_add(guid, car)
            return {"why": why, "laps": CUT_DT_LAPS}

    def give_back_view(self, now: float) -> dict:
        """What the hub and the panel read: the obligations that are open ({id, car, creditors, left_s}) and the cases left for the director."""
        with _lock:
            gb = self.giveback
            label = lambda c: self.gb_names.get(c) or f"#{c}"
            clean = lambda s: str(s).replace('"', "'").replace("\\", "/")[:24]   # (the hub reads the state with patterns: no quote or backslash in a name)
            obs = [{**o, "names": ", ".join(clean(label(c)) for c in o["creditors"])} for o in (gb.open_obligations(now) if gb else [])]
            return {"obligations": obs, "give_back_reviews": list(gb.reviews) if gb else []}

    def cuts_view(self, rule: dict | None) -> dict:
        """The counter of the hub: {cuts: {car: n}, cuts_rule}. n includes CSP reports; native lap cuts are ignored at ingress.
        Practice and qualifying are informational (`cuts_info`): the cut only invalidates the lap, so the hub says "TRACK LIMITS · LAP INVALID" and shows no rounds; the ladder is a race's."""
        with _lock:
            session = self.session_ref if isinstance(self.session_ref, dict) else {}   # (a test may hold a bare object as the session reference: the default rule is always there now)
            if not (rule and session.get("session_type") in (1, 2, RACE_TYPE)) or (self.server_id and cuts_off_peek(self.server_id, session.get("session_type"))):
                return {"cuts": {}, "cuts_rule": None}
            if session.get("session_type") in (1, 2):
                return {"cuts": {str(c): n for c, n in sorted(self.cuts_client.items())},
                        "cuts_rule": {k: rule[k] for k in ("cap", "max", "per", "step")}, "cuts_info": True}
            cars = set(self.cuts_server) | set(self.cuts_client)
            cuts = {str(c): max(self.cuts_server.get(c, 0), self.cuts_client.get(c, 0)) for c in sorted(cars)}
            extra = ({"cuts_round": {c: n % (rule["max"] + 1) for c, n in cuts.items()},
                      "cuts_rounds": {c: n // (rule["max"] + 1) for c, n in cuts.items()},
                      "cuts_ladder": list(rule["ladder"])}
                     if rule.get("ladder") else {})
            return {"cuts": cuts, "cuts_rule": {k: rule[k] for k in ("cap", "max", "per", "step")}, **extra}

    def snapshot(self, running: bool = True, now: float | None = None) -> dict:
        rule = cut_rule_peek(self.server_id) if self.server_id else None   # (the cache only: this is also taken from the event loop and under the caller's lock, so no database; race-state refreshes it first)
        with _lock:
            at = self.clock.time() if now is None else now
            notices = [{"id": n["id"], "kind": n["kind"], "left_s": math.ceil(n["until"] - at), "text": n["text"], "to": n["to"]} for n in self.notices if n["until"] > at]
            nascar = {**self.nascar.snapshot(), "next_delay_min": self.next_delay_s // 60, "formation_laps": self.lap_base} if self.nascar else None   # (formation_laps: the game counts them in its lap number, the race does not)
            return {"rev": self.rev, "ts": int(self.ts), "running": running, "flag": self.flag, "red_ref": self.red_ref, "pace_kmh": self.pace_kmh, "penalties": list(self.penalties), "stopgo": [{"id": g["id"], "car_id": c, "need": g["need"], "acc": round(g["acc"], 1)} for c, g in sorted(self.stopgos.items())], "notices": notices,
                    "vsc_id": self.vsc_id, "grace_left": self.grace_left(now), "tolerance_kmh": self.tolerance_kmh if self.flag in SLOWING else None,
                    "vsc_penalty": dict(self.vsc_penalty) if self.flag in SLOWING else None, "violations": list(self.violations), "exempt": list(self.exempt), "nascar": nascar, "start_hold": self.start_hold_view(), "caution": self.caution.snapshot() if self.caution else None, "caution_eta": self.caution_eta(),
                    "proposal": self.watch.proposal, "auto_yellow": self.auto_yellow, "auto_pace": self.auto_pace, "pacecar": self.pace_car_state(), "pace_steam_id": self.pace_guid,
                    "nascar_next_delay_min": self.next_delay_s // 60, "drs": self.drs.view() if self.drs else None, "zones": list(self.zones), "sector_flags": [{**self.zones[i], "kind": k} for i, k in sorted(self.sector_flags.items()) if i < len(self.zones)],
                    "mandatory_pit": self.mpit_view(),
                    "pit_limit": {"limit_kmh": self.pit_limit["limit_kmh"], "tolerance_kmh": self.pit_limit["tolerance_kmh"], **({"entry": self.pit_entry} if self.pit_entry is not None else {})} if self.pit_limit else None, **self.cuts_view(rule), **self.give_back_view(self.clock.time() if now is None else now)}


def cuts_off_peek(server_id: int, session_type: object) -> bool:
    """Whether the applied session switched the track-limit cuts off for this kind of session (1 practice, 2 qualifying, 3 race): the live Instance knows (`cuts_off`, loaded before the first UDP event and on every apply), no cache that could be missing."""
    try:
        from app import supervisor   # (late: supervisor imports this module)
        return {1: "practice", 2: "qualify", RACE_TYPE: "race"}.get(session_type) in (getattr(supervisor.get(server_id), "cuts_off", None) or ())
    except Exception:   # noqa: BLE001 - never break the state every hub reads
        return False


def cut_rule_peek(server_id: int) -> dict | None:
    """The cut rule as it was last read (no database, no waiting): what the state snapshot shows."""
    try:
        from app.league import cut_rule_cached   # (late: league imports servers, which imports this module)
        return cut_rule_cached(server_id)
    except Exception:   # noqa: BLE001 - the counter must never break the state every hub reads
        return None


def cut_rule_of(server_id: int) -> dict | None:
    """The cut rule of the league event running on this server (app/league.py `cut_rule`), read from the database when the cache is stale: only from a request thread, never the event loop or under the lock.
    None when the database cannot say: the counter is only a screen."""
    try:
        from app.league import cut_rule   # (late: league imports servers, which imports this module)
        return cut_rule(server_id)
    except Exception:   # noqa: BLE001 - never let the counter break the state every hub reads
        log.warning("cut rule of server %s could not be read", server_id, exc_info=True)
        return None


def flag_modes_peek(server_id: int) -> dict | None:
    """The league's modes of the automatic flags as last read (no database, no waiting): None when missing or old."""
    try:
        from app.league import flag_modes_cached
        return flag_modes_cached(server_id)
    except Exception:   # noqa: BLE001 - never let this break the monitor
        return None


def flag_modes_stale(server_id: int) -> bool:
    try:
        from app.league import flag_modes_stale as stale
        return stale(server_id)
    except Exception:   # noqa: BLE001
        return False


def flag_modes_of(server_id: int) -> dict | None:
    """The same modes, read from the database when the cache is stale: only from a request thread."""
    try:
        from app.league import flag_modes
        return flag_modes(server_id)
    except Exception:   # noqa: BLE001
        log.warning("automatic-flag modes of server %s could not be read", server_id, exc_info=True)
        return None


def flag_rules_peek(server_id: int) -> dict | None:
    try:
        from app.league import flag_rules_cached   # (late: league imports servers, which imports this module)
        return flag_rules_cached(server_id)
    except Exception:   # noqa: BLE001 - never let this break the monitor
        return None


def flag_rules_stale(server_id: int) -> bool:
    try:
        from app.league import flag_rules_stale as stale
        return stale(server_id)
    except Exception:   # noqa: BLE001
        return False


def flag_rules_of(server_id: int) -> dict | None:
    """Read from the database when the cache is stale: only from a request thread or a worker."""
    try:
        from app.league import flag_rules
        return flag_rules(server_id)
    except Exception:   # noqa: BLE001
        log.warning("flag rules of server %s could not be read", server_id, exc_info=True)
        return None


def drs_rule_peek(server_id: int) -> dict | None:
    """The DRS rule as it was last read (no database, no waiting): what the monitor uses on the event loop."""
    try:
        from app.league import drs_rule_cached   # (late: league imports servers, which imports this module)
        return drs_rule_cached(server_id)
    except Exception:   # noqa: BLE001 - never let this break the monitor
        return None


def drs_rule_stale(server_id: int) -> bool:
    try:
        from app.league import drs_rule_stale as stale
        return stale(server_id)
    except Exception:   # noqa: BLE001
        return False


def drs_rule_of(server_id: int) -> dict | None:
    """The same rule, read from the database when the cache is stale: only from a request thread or a worker."""
    try:
        from app.league import drs_rule
        return drs_rule(server_id)
    except Exception:   # noqa: BLE001
        log.warning("DRS rule of server %s could not be read", server_id, exc_info=True)
        return None


def give_back_rule_peek(server_id: int) -> dict | None:
    """The rule of the advantage gained off the track as it was last read (no database, no waiting): what the monitor uses on the event loop."""
    try:
        from app.league import give_back_rule_cached   # (late: league imports servers, which imports this module)
        return give_back_rule_cached(server_id)
    except Exception:   # noqa: BLE001 - never let this break the monitor
        return None


def give_back_rule_stale(server_id: int) -> bool:
    try:
        from app.league import give_back_rule_stale as stale
        return stale(server_id)
    except Exception:   # noqa: BLE001
        return False


def give_back_rule_of(server_id: int) -> dict | None:
    """The same rule, read from the database when the cache is stale: only from a request thread."""
    try:
        from app.league import give_back_rule
        return give_back_rule(server_id)
    except Exception:   # noqa: BLE001
        log.warning("give-back rule of server %s could not be read", server_id, exc_info=True)
        return None


def on_excursion(server_id: int, session: object, car_id: int, ms: int, lap: int, spline: float, now: float | None = None) -> None:
    """The game of a car reported an excursion off the track (stewards/report): it goes to the advantage judge when there is one (a race with the rule on)."""
    if (session or {}).get("session_type") != RACE_TYPE:
        return
    rc = _states.get(server_id)
    if rc and rc.session_ref is session:
        rc.give_back_report(car_id, time.time() if now is None else now, ms, lap, spline)


def annotate_pits(server_id: int, session: object, lb: dict) -> dict:
    """The live board's «Paradas» and «Neum.»: `PitStops` (visits in which the car stood still) and `TyreCompound` (what its hub last said), added to each driver of `lb` that has any. Additive: a site
    that does not know the keys ignores them."""
    with _lock:
        rc = _states.get(server_id)
        if not rc or rc.session_ref is not session:
            return lb
        stops, tyres, lane, last = dict(rc.pit_stops), dict(rc.tyre_now), set(rc._visit_start), dict(rc.pit_last_ms)
    for e in lb.get("ConnectedDrivers", []) + lb.get("DisconnectedDrivers", []):
        cid = e["CarInfo"]["CarID"]
        if cid in stops:
            e["PitStops"] = stops[cid]
        if cid in tyres:
            e["TyreCompound"] = tyres[cid]
        if cid in last and last[cid][0] == str(e["CarInfo"].get("DriverGUID") or ""):   # (the slot may be somebody else's now)
            e["LastPitTimeMs"] = last[cid][1]
        if cid in lane:
            e["InPitLane"] = True   # (what the car's hub says: a car without it never has the key)
    return lb


def on_cuts(server_id: int, session: object, car_id: int, n: int, from_client: bool = False) -> None:
    """CSP reports count in driving sessions; only races apply the penalty ladder."""
    if (from_client and n <= 0) or not isinstance(session, dict) or session.get("session_type") not in (1, 2, RACE_TYPE):
        return
    rc = state_of(server_id, True, session, create=True)
    if rc and not from_client:
        # This ingress closes a lap; add_cuts(0) also serves monitor reconciliation.
        with _lock:
            rc._pit_lap.discard(car_id)
        # Native cuts will only be recorded in a future shadow mode; they never count.
        return
    if rc and car_id != rc.pace_car:
        from app import supervisor   # supervisor owns the ACSP driver identities
        inst = supervisor.get(server_id)
        guid = ((inst.acsp.cars.get(car_id) or {}).get("driver_guid") or "") if inst else ""
        rc.add_cuts(car_id, n, from_client, cut_rule_peek(server_id), str(guid))


MAX_CUT_DUES_PENDING = 10000
MAX_NEUTRAL_DUES_PENDING = 500
_neutral_dues_pending: dict[tuple, dict] = {}   # the time penalties of VSC / FCY waiting to be written: protected by _lock, retained across session changes


def pending_neutral_dues() -> list[dict]:
    with _lock:
        return [dict(row) for row in _neutral_dues_pending.values()]


def acknowledge_neutral_dues(rows: list[dict]) -> None:
    with _lock:
        for r in rows:
            _neutral_dues_pending.pop((r["server_id"], r["flag_id"], r["car"], r["generation"], r["level"]), None)


_cut_dues_pending: dict[tuple, dict] = {}   # protected by _lock, retained across session changes


RESTORE_GRACE_S = 10   # s of grace a VSC / FCY brought back after a manager restart gives (the drivers were already driving to it; the judges start from here)
RESTORE_MAX_AGE_S = 180.0   # a flag saved longer ago than this is not brought back (the manager was down for minutes: the director has moved on)


def restore_flag(rc: "RaceControl", saved: dict | None, now: float, field=None) -> bool:
    """A manager that restarted in the middle of a session starts green: if the director's flag of a moment ago was saved for THIS session, put it back. True when it did."""
    try:
        if not isinstance(saved, dict) or not -5.0 <= now - float(saved.get("at", 0)) <= RESTORE_MAX_AGE_S or saved.get("flag") not in ("yellow", *SLOWING):
            return False
        with _lock:   # (the check "still green" and the flag are ONE step: a director's flag in between is never overwritten)
            if rc.flag != "green":
                return False
            caution = saved.get("caution") is True and saved["flag"] == "yellow" and field is not None   # (a caution: the field lets it start as a plain one behind the pace car)
            rc.set_flag(saved["flag"], saved.get("pace_kmh"), grace_s=RESTORE_GRACE_S, field=field if caution else None, tolerance_kmh=TOL_DEFAULT if saved.get("tolerance_kmh") is None else saved["tolerance_kmh"],   # (0 is a valid, strict tolerance: `or` would have relaxed it to the default)
                penalty=saved.get("penalty"), now=now, source="restore")
            if caution and saved.get("pace_out") is True and rc.pace_car is not None:   # (the pace car was out leading it: it keeps leading, the lap count of the caution starts again from here)
                rc.pace_out, rc.pace_tp, rc.pace_park = True, False, False
    except (ValueError, TypeError):
        return False
    rc.audit("flag_restored", flag=saved["flag"], executed=True)
    return True


_box_cache: dict[tuple, dict] = {}


def _pace_box(track, config, slot) -> list[float] | None:
    """[x, z] of the pit box of `slot` on this layout (the AC_PIT_<slot> kept by app/pitentry.py), None when unknown. Read once per layout."""
    if not track or slot is None:
        return None
    key = (track, config or "")
    if key not in _box_cache:
        data = {}
        try:
            from app import pitentry
            p = pitentry.boxes_path(str(track), str(config or ""))
            if p and p.is_file():
                data = json.loads(p.read_text())
        except (OSError, ValueError, ImportError):
            data = {}
        if len(_box_cache) > 64:
            _box_cache.clear()
        _box_cache[key] = data if isinstance(data, dict) else {}
    b = _box_cache[key].get(str(slot))
    return [round(float(b[0]), 2), round(float(b[2]), 2)] if isinstance(b, list) and len(b) >= 3 else None


def pending_cut_dues() -> list[dict]:
    with _lock:
        return [dict(row) for row in _cut_dues_pending.values()]


from app.rulebook import Detectors   # noqa: E402  (after the module's own names: rulebook imports nothing of this module)

FLAG_DEFAULTS = {k: getattr(Detectors(), k).model_dump() for k in ("blue", "yellow", "meatball", "black", "red")}   # what a server with no applied rulebook uses
MAX_FLAG_DUES_PENDING = 2000
DAMAGE_FRESH_S = 30.0   # s a damage report counts (the hub repeats it while the car is damaged)
_flag_dues_pending: dict[tuple, dict] = {}   # sanctions for ignored flags waiting to be written (protected by _lock, retained across session changes)
_flag_served: set[tuple] = set()   # keys of flag drive-throughs served, waiting to be written


def pending_flag_dues() -> list[dict]:
    with _lock:
        return [dict(row) for row in _flag_dues_pending.values()]


def pending_flag_served() -> set[tuple]:
    with _lock:
        return set(_flag_served)


def acknowledge_flag(rows: list[dict], served: set[tuple]) -> None:
    with _lock:
        for row in rows:
            _flag_dues_pending.pop((row["server_id"], row["session_key"], row["driver_guid"], row["kind"], row["seq"]), None)
        _flag_served.difference_update(served)


MAX_DRS_DUES_PENDING = 2000
_drs_dues_pending: dict[tuple, dict] = {}   # DRS offences waiting to be written (protected by _lock, retained across session changes)
_drs_served: set[tuple] = set()   # keys of DRS drive-throughs served, waiting to be written


def pending_drs_dues() -> list[dict]:
    with _lock:
        return [dict(row) for row in _drs_dues_pending.values()]


def pending_drs_served() -> set[tuple]:
    with _lock:
        return set(_drs_served)


def acknowledge_drs(rows: list[dict], served: set[tuple]) -> None:
    with _lock:
        for row in rows:
            _drs_dues_pending.pop((row["server_id"], row["session_key"], row["driver_guid"], row["period"]), None)
        _drs_served.difference_update(served)


_cut_served: set[tuple] = set()   # keys of drive-through dues served, waiting to be written (protected by _lock; outlives the RaceControl that saw the pit pass)


def pending_cut_served() -> set[tuple]:
    with _lock:
        return set(_cut_served)


def acknowledge_cut_served(keys: set[tuple]) -> None:
    with _lock:
        _cut_served.difference_update(keys)


def acknowledge_cut_dues(rows: list[dict]) -> None:
    with _lock:
        for row in rows:
            _cut_dues_pending.pop((row["server_id"], row["session_key"], row["driver_guid"], row["round"]), None)


_states: dict[int, RaceControl] = {}


def state_of(server_id: int, running: bool, session_ref: object = None, create: bool = False) -> RaceControl | None:
    """The state of a server: forgotten when it is not running or the session changed (a new RaceControl starts green, with `rev` one ahead so clients notice the reset)."""
    with _lock:
        rc = _states.get(server_id)
        if rc and (not running or rc.session_ref is not session_ref):
            rc.audit("session_end", flag=rc.flag, running=running, executed=True)
            _old = _states.pop(server_id, None)
            rc = None
            if running and session_ref is not None:   # a session change: tell the hub clients (rev moves on) that the old flag is gone
                fresh = RaceControl(session_ref)
                fresh.server_id = server_id
                fresh.rev = 1
                old = _old
                fresh.auto_pace = old.auto_pace
                fresh.auto_yellow, fresh.pace_car, fresh.pace_car_kmh, fresh.pace_guid = old.auto_yellow, old.pace_car, old.pace_car_kmh, old.pace_guid
                fresh.auto_off = set(old.auto_off)   # (the director's choices outlive the session)
                same = lambda k: old.session_ref.get(k) == session_ref.get(k)
                if isinstance(old.session_ref, dict) and isinstance(session_ref, dict) and same("track") and same("track_config"):   # the reference laps of the VSC (best clean lap of each car model) come from practice and qualifying too: they survive the session change on the same track
                    fresh.reflaps.carry_from(old.reflaps)
                _states[server_id] = fresh
                fresh.audit("session_start", flag=fresh.flag, previous_flag=old.flag, executed=True)
                return fresh
        if rc is None and create and running:
            rc = _states[server_id] = RaceControl(session_ref)
            rc.server_id = server_id
            rc.audit("session_start", flag=rc.flag, executed=True)
        return rc


def speed_kmh(car: dict) -> float | None:
    v = car.get("velocity")
    return math.hypot(v[0], v[2]) * 3.6 if v and len(v) >= 3 else None


def on_lap(server_id: int, leader_laps: int, car_id: int | None = None) -> tuple[RaceControl | None, list[tuple]]:
    """Feed only the leaderboard maximum; a crossing also drains a waiting finish."""
    with _lock:
        rc = _states.get(server_id)
        if not rc or not rc.nascar:
            return rc, []
        if rc.finish_wait is not None and car_id in rc.finish_wait:
            rc.finish_wait.remove(car_id)
            rc._bump()
        rc.leader_laps_seen = max(rc.leader_laps_seen, leader_laps)
        if rc.formation:
            return rc, []   # (the formation lap is not a lap of the race)
        before = rc.nascar.snapshot()
        actions = rc.nascar.on_leader_lap(max(0, leader_laps - rc.lap_base))
        if before != rc.nascar.snapshot():
            rc._bump()
        return rc, actions
