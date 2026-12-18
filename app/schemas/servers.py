"""Pydantic schemas of the /servers API: the bodies the panel and the calendar send and the shapes the manager answers with.

Pure data (no I/O, no manager state). Moved out of `app/servers.py` unchanged; `servers` re-exports every name, so
`from app.servers import SessionIn` keeps working. `Scalar` is the value type of one INI key.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator, model_validator, ValidationInfo

from app.live.nascar import MAX_SHARE, MAX_SHARES, MAX_TOTAL
from app.rulebook import CutRule, DrsRule, Rulebook

Scalar = str | int | float | bool

SETUP_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")   # a file name under the server's setups/ (without «.ini»): no slash, no spaces, so nothing can escape the folder or add INI keys
MAX_SLOTS = 50


LABEL_SYMBOLS = frozenset(" -_.,()#+&!|/—–")   # what a NAME may hold besides letters and digits: no quotes, backslashes, «:», <>?*%;$ or backticks («|», «/», dashes and emojis are let in: leagues write them in names, owner 2026-12-17; no name is used as a file path)
WIN_RESERVED = frozenset(("CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))))   # device names Windows will not take as a file or folder, with any extension
KEY = re.compile(r"^[A-Za-z0-9_]{1,64}$")   # a section or key of the INI files
SEGMENT = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_. -]{0,78}[A-Za-z0-9_.-])?\Z")   # one folder name (a track, its layout, a car): no slash, no «..»; spaces only inside (vir/«full course»)


def _emoji(ch: str) -> bool:
    """A pictogram (flags included) or what glues one together (joiner, variant selector, skin tone). Never an ASCII symbol, a letter or a control."""
    return ord(ch) > 0x2000 and (unicodedata.category(ch) == "So" or ch in "\u200d\ufe0f" or 0x1F3FB <= ord(ch) <= 0x1F3FF)


def _label(v: str) -> str:
    """A name people read (a server, a session, a class, a driver, a team): Latin letters, digits and a few symbols, starting with a letter or a digit, not ending in a dot or a space, no doubled dots,
    no Windows device name, 80 characters at most, NFC. An apostrophe at the start once broke the Windows path of a race; a quote or a newline could add INI keys. (Cyrillic or CJK letters are refused
    on purpose: acServer on Windows converts them to «?» and a look-alike letter can impersonate another name.)"""
    v = unicodedata.normalize("NFC", v).strip()   # (spaces at the ends are trimmed, not refused: a pasted name)
    if v and (len(v) > 80 or not (v[0].isalnum() or _emoji(v[0])) or v.endswith(".") or ".." in v or v.split(".", 1)[0].upper() in WIN_RESERVED
              or any(not ((ch.isalnum() and ord(ch) < 0x250) or ch in LABEL_SYMBOLS or _emoji(ch)) for ch in v)):
        raise ValueError("a name has Latin letters, digits and emojis and ' -_.,()#+&!|/—–' only (no quotes, backslashes or colons), starts with a letter, a digit or an emoji, does not end in a dot")
    return v


def _label_field(v: str, info: ValidationInfo) -> str:
    """`_label` for what comes IN. What is already saved (context {"stored": True}) is read as it was saved: a name from before the rule must not make a whole list answer 500. Control characters stay out."""
    if (info.context or {}).get("stored"):
        if any(ord(ch) < 32 for ch in v):
            raise ValueError("a name has no control characters")
        return v
    return _label(v)


_PERSON_SWAP = str.maketrans({"'": "\u2019", '"': "\u201d", "\\": "-", ":": "-"})


def _person(v: str) -> str:
    """A driver's or a team's name as it comes, made safe instead of refused (one odd name must not stop a whole session): quotes become typographic ones, «\\» and «:» a dash, line breaks a space,
    and whatever `_label` would not take is left out. Nothing left that opens an INI line, a path or HTML. May come out empty."""
    v = unicodedata.normalize("NFC", v).translate(_PERSON_SWAP)
    v = "".join(" " if ch.isspace() or ord(ch) < 32 else ch if (ch.isalnum() and ord(ch) < 0x250) or ch in LABEL_SYMBOLS or ch in "\u2019\u201d" or _emoji(ch) else "" for ch in v)
    v = " ".join(v.split())
    while ".." in v:
        v = v.replace("..", ".")
    while v and not (v[0].isalnum() or _emoji(v[0])):
        v = v[1:]
    v = v[:60].rstrip(". ")
    return "" if v.split(".", 1)[0].upper() in WIN_RESERVED else v


def _segment(v: str) -> str:
    """A track, a layout or a car as the folder it is in: the game's folder names, never a path."""
    if v and (not SEGMENT.fullmatch(v) or ".." in v):
        raise ValueError("a track, layout or car is one folder name (letters, digits, «_», «-», «.»)")
    return v


def _no_control(v):
    """Any text that reaches an INI file: no control characters (a newline adds keys)."""
    if isinstance(v, str) and any(unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp", "Cs") for ch in v):
        raise ValueError("text with control or invisible characters (a line break, a tab, a right-to-left mark) is not accepted")
    return v


def _folder_name(v: str) -> str:
    """A skin or car folder name as it goes into the entry list: one path segment, no control characters (a newline would add INI keys)."""
    if v and (len(v) > 80 or v in (".", "..") or "/" in v or "\\" in v or any(ord(ch) < 32 or ord(ch) == 127 for ch in v) or v != v.strip()):
        raise ValueError("a folder name is one path segment of 80 characters at most, without control characters")
    return v


def _setup_name(v: str) -> str:
    if v and (not SETUP_NAME.fullmatch(v) or ".." in v or v.startswith(".") or v.lower().endswith(".ini")):
        raise ValueError("a setup name has letters, digits, «_», «-» and «.» only (no «..», not starting with a dot, without the «.ini»), 80 at most")
    return v


class ServerIn(BaseModel):
    name: str = Field(min_length=1)
    config: dict[str, dict[str, Scalar]] = {}
    entry_list: list[dict[str, Scalar]] = []

    _name = field_validator("name")(_label_field)

    @model_validator(mode="after")
    def _texts(self):
        for sec, kv in [*self.config.items(), *((f"CAR_{i}", c) for i, c in enumerate(self.entry_list))]:   # (a list, not one dict: a «CAR_0» in the config must not hide behind the entry list's own)
            if not KEY.fullmatch(sec):
                raise ValueError("a section name is letters, digits and «_» only")
            if sec.upper().startswith("WEATHER_"):   # (the raw config of a server: the same limits the weather form has; keys in any case, numbers as text too, what is missing counts 0)
                up = {k.upper(): v for k, v in kv.items()}
                if len(up) != len(kv):
                    raise ValueError("a weather key appears twice (the same name in capitals and in small letters)")
                def num(key):
                    v = up.get(key, 0)
                    try:
                        x = float(v) if not isinstance(v, bool) else float("nan")
                    except (TypeError, ValueError, OverflowError):
                        x = float("nan")
                    if x != x or abs(x) == float("inf") or (x < 0 and key != "BASE_TEMPERATURE_AMBIENT" and key != "BASE_TEMPERATURE_ROAD"):
                        raise ValueError(f"{key} must be a plain number (no text, true/false, nan, infinity) and not negative")
                    return x
                weather_limits(num("BASE_TEMPERATURE_AMBIENT"), num("BASE_TEMPERATURE_ROAD"), num("VARIATION_AMBIENT"), num("VARIATION_ROAD"), num("WIND_BASE_SPEED_MIN"), num("WIND_BASE_SPEED_MAX"))
            for k, v in list(kv.items()):
                if k.upper() in ("DRIVERNAME", "TEAM") and isinstance(v, str):
                    v = kv[k] = _person(v)
                if not KEY.fullmatch(k):
                    raise ValueError("a key is letters, digits and «_» only (no «=», «;», «#», brackets)")
                _no_control(v)
                if k.upper() == "NAME" and isinstance(v, str):
                    _label(v)
                elif sec.upper() == "SERVER" and k.upper() in ("CONFIG_TRACK",) and isinstance(v, str):
                    _segment(v)
                elif sec.upper() == "SERVER" and k.upper() == "CARS" and isinstance(v, str):
                    for car in v.split(";"):
                        _segment(car)
                elif sec.upper() == "SERVER" and k.upper() == "TRACK" and isinstance(v, str) and not re.fullmatch(r"csp/\d+/\.\./[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", v):
                    _segment(v)   # (the manager adds «csp/<build>/../» itself when it writes the file; one it stored before is accepted)
        return self


class ServerOut(BaseModel):
    id: int
    name: str
    base_port: int
    ports: dict[str, int]
    config: dict[str, dict[str, Scalar]]
    entry_list: list[dict[str, Scalar]]
    wake: str = "always"
    stewards: str = "off"
    limits: dict = {}  # {cpu_percent, mem_mb, enforced}: caps of this server, applied the next time it starts (supervisor.limit_prefix)
    integrity: str = "warn"
    integrity_extras: bool = False
    welcome: str = ""
    csp_extra: str = ""
    start_lock: bool = True  # False: the game's own jump-start rule applies (csp_off token `startlock`)
    csp_scripts: dict[str, bool] = {}  # {hub, trainer, nascar}: which OPR CSP scripts this server sends (app/csp.py)
    weather_plan: dict | None = None  # played to CSP clients as hidden chat commands (app/live/cspweather.py)
    session: dict | None = None  # the last SessionIn applied through /apply (None for a server never set up from the panel)
    max_slots: int = 50  # the most cars one server of this installation may hold (the plan's cap, ACM_MAX_SLOTS): the panel keeps the places within it


def weather_limits(ambient, road, ambient_var, road_var, wind_min, wind_max) -> None:
    """What the real acServer checks at start and answers with «ERROR: Max ... cannot exceed» (measured 2026-12-13): the server then does not start at all."""
    if ambient + ambient_var > 45:
        raise ValueError("ambient temperature plus its variation cannot exceed 45 °C (acServer would not start)")
    if ambient + road + ambient_var + road_var > 75:
        raise ValueError("road temperature (ambient + road + both variations) cannot exceed 75 °C (acServer would not start)")
    if wind_min > 40 or wind_max > 40:
        raise ValueError("the base wind cannot exceed 40 km/h (acServer would not start)")


class WeatherIn(BaseModel):
    """One [WEATHER_n] block. acServer cycles through them; the name is only sent to the clients (they need it installed). With CSP the name
    ends in `_type=<WeatherFX id>` (3_clear_type=15, 7_heavy_clouds_type=7 for rain): CSP clients show that weather, others the stock folder."""

    graphics: str = Field(default="3_clear", pattern=r"^[\w.\-=]{1,80}$")   # CSP weather names carry _type=<id> (WeatherFX type)
    ambient: int = Field(default=18, ge=-10, le=45)  # °C (acServer refuses to start above 45 once the variation is added: see `_limits`)
    road: int = Field(default=6, ge=-20, le=50)  # °C ABOVE the ambient (acServer's BASE_TEMPERATURE_ROAD is relative)
    ambient_var: int = Field(default=1, ge=0, le=20)
    road_var: int = Field(default=1, ge=0, le=20)
    wind_min: int = Field(default=0, ge=0, le=40)  # km/h (acServer refuses to start with a base wind above 40)
    wind_max: int = Field(default=0, ge=0, le=40)
    wind_direction: int = Field(default=0, ge=0, le=359)  # degrees
    wind_direction_var: int = Field(default=0, ge=0, le=359)

    @model_validator(mode="after")
    def _limits(self):
        weather_limits(self.ambient, self.road, self.ambient_var, self.road_var, self.wind_min, self.wind_max)
        return self


class DynamicTrackIn(BaseModel):
    session_start: int = Field(default=95, ge=0, le=100)  # grip % when the session starts
    randomness: int = Field(default=2, ge=0, le=100)
    session_transfer: int = Field(default=90, ge=0, le=100)  # % of the grip carried to the next session
    lap_gain: int = Field(default=130, ge=0, le=1000)  # laps for the track to gain one grip point


class OptionsIn(BaseModel):
    """server_cfg.ini [SERVER] options. A field left out (None) keeps whatever the server has now; names are the
    INI keys in lower case, so `field.upper()` is the key."""

    sun_angle: int | None = Field(default=None, ge=-80, le=80)  # time of day: 0 = 13:00, 16 degrees per hour
    time_of_day_mult: int | None = Field(default=None, ge=0, le=100)  # clock speed
    abs_allowed: int | None = Field(default=None, ge=0, le=2)  # 0 off, 1 factory, 2 forced on
    tc_allowed: int | None = Field(default=None, ge=0, le=2)
    stability_allowed: bool | None = None
    autoclutch_allowed: bool | None = None
    tyre_blankets_allowed: bool | None = None
    force_virtual_mirror: bool | None = None
    damage_multiplier: int | None = Field(default=None, ge=0, le=1000)  # % (acServer accepts >100 for severe damage)
    fuel_rate: int | None = Field(default=None, ge=0, le=1000)  # % of normal consumption
    tyre_wear_rate: int | None = Field(default=None, ge=0, le=1000)
    allowed_tyres_out: int | None = Field(default=None, ge=-1, le=4)  # wheels outside the line before a cut; -1 = never
    legal_tyres: str | None = Field(default=None, pattern=r"^[\w;]{0,60}$")  # e.g. "SV;S;M;H"
    max_ballast_kg: int | None = Field(default=None, ge=0, le=10000)
    start_rule: int | None = Field(default=None, ge=0, le=2)  # 0 locked until green, 1 teleport to pits, 2 drive-through
    race_gas_penalty_disabled: bool | None = None
    max_contacts_per_km: int | None = Field(default=None, ge=-1, le=50)  # -1 = off
    race_over_time: int | None = Field(default=None, ge=0, le=3600)  # s the race stays open after the winner
    result_screen_time: int | None = Field(default=None, ge=0, le=600)
    qualify_max_wait_perc: int | None = Field(default=None, ge=0, le=1000)   # % of the best lap the qualifying waits at 0 for the cars still on their lap (the manager writes 120 when nobody says; 0 = ends at 0)
    race_pit_window_start: int | None = Field(default=None, ge=0, le=720)  # minutes; 0 and 0 = no window
    race_pit_window_end: int | None = Field(default=None, ge=0, le=720)
    kick_quorum: int | None = Field(default=None, ge=0, le=100)  # % of votes
    voting_quorum: int | None = Field(default=None, ge=0, le=100)
    vote_duration: int | None = Field(default=None, ge=1, le=300)
    block_votes: bool | None = None  # True: no vote (kick / restart / next session) can pass: quorums 200 %, 1 s long (server_service.BLOCK_VOTES); False: lifts OUR block (writes 85/80/20, the AC template's) and leaves a vote field sent in the same request; True wins over the three fields above
    blacklist_mode: int | None = Field(default=None, ge=0, le=2)  # 0 plain kick, 1 until restart, 2 permanent ban
    client_send_interval_hz: int | None = Field(default=None, ge=10, le=60)
    weather: list[WeatherIn] | None = Field(default=None, max_length=10)  # None = keep the current blocks
    dynamic_track: DynamicTrackIn | None = None


class EntryIn(BaseModel):
    """One slot of the entry list. With a `guid` only that driver can take it (needs the list locked or not)."""

    model: str
    skin: str = ""
    driver_name: str = Field(default="", max_length=60)
    team: str = Field(default="", max_length=60)
    guid: str = Field(default="", pattern=r"^(\d{17}(;\d{17})*)?$")  # SteamID64; several joined by ';' share the car
    ballast: int = Field(default=0, ge=0, le=10000)  # kg (acServer takes any value; the cfg's MAX_BALLAST_KG follows it, ini_generator.server_cfg)
    restrictor: int = Field(default=0, ge=0, le=100)  # % (acServer's own hard cap: >100 aborts the start)
    spectator: bool = False
    fixed_setup: str = ""   # name (without «.ini») of an uploaded setup (/content/setups) this car is locked to; the entry list gets FIXED_SETUP=<name>.ini

    _setup = field_validator("fixed_setup")(_setup_name)
    _skin = field_validator("skin")(_folder_name)
    _driver = field_validator("driver_name", "team", mode="before")(lambda v: _person(v) if isinstance(v, str) else v)
    _model = field_validator("model")(_segment)


class NascarSessionIn(BaseModel):
    total: int = Field(ge=2, le=MAX_TOTAL)
    shares: list[Annotated[float, Field(gt=0, le=MAX_SHARE, allow_inf_nan=False)]] | None = Field(default=None, min_length=1, max_length=MAX_SHARES)


UNLIMITED_MIN = 30000   # «unlimited» session time (20 days): acServer has no such switch. Measured on a real acServer: 65535 min overflows its 32-bit millisecond clock (timeleft comes out NEGATIVE and the session would end at once); the largest safe value is 35791 min, 30000 leaves room


class SequenceStep(BaseModel):
    """One session of a session sequence (app/sessionpatch.py): what acServer will play at this position of the cycle."""

    kind: Literal["practice", "qualify", "race"]
    name: str = Field(min_length=1, max_length=40)
    _label_name1 = field_validator("name")(_label_field)
    time_min: int = Field(default=0, ge=0, le=1440)   # minutes; a race by laps has 0
    laps: int = Field(default=0, ge=0, le=999)        # a race by laps; practice and qualify have 0
    wait_s: int = Field(default=0, ge=0, le=600)      # the wait before the session starts (any kind: acServer counts it from the moment the session begins)
    over_s: int | None = Field(default=None, ge=0, le=3600)   # RACE ONLY: seconds the race stays open after the winner finishes, for the rest to get in; None = the server's own RACE_OVER_TIME
    result_s: int | None = Field(default=None, ge=0, le=600)  # seconds the results are shown when this session ends, before the next one is set up (every kind); None = the server's own RESULT_SCREEN_TIME
    cut: int | None = Field(default=None, ge=0, le=50)        # STAGE 1 or 2 only: how many cars are cut at the end of it; None = the automatic cut (F1's 6 and 6 with 22 cars, scaled to the grid)
    stage: int | None = Field(default=None, ge=1, le=3)       # QUALIFY ONLY: this step is stage 1, 2 or 3 of a knockout qualifying like Formula 1's (Q1, Q2, Q3: app/knockout.py): the slowest are cut and held in the pits for the next stage
    run_interval_s: int | None = Field(default=None, ge=5, le=300)   # QUALIFY ONLY: qualifying by single-car runs like IndyCar's ovals (app/singlerun.py): one car is let out of the pits every this many seconds, None = a normal qualifying
    run_warmup: int = Field(default=1, ge=0, le=5)            # single runs: laps at the start of a run that do not count (the one that leaves the pits)
    run_laps: int = Field(default=2, ge=1, le=10)             # single runs: the timed laps of a run (2 on the short ovals, 4 at Indianapolis)

    @model_validator(mode="after")
    def _has_a_length(self) -> SequenceStep:
        if self.kind != "race" and (self.laps or not self.time_min):
            raise ValueError("a practice or a qualify is timed: time_min > 0 and no laps")
        if self.kind == "race" and bool(self.laps) == bool(self.time_min):
            raise ValueError("a race is by laps or by time, one of them")
        if self.kind != "race" and self.over_s is not None:
            raise ValueError("over_s: only a race waits for the others to finish after the winner")
        if self.stage is not None and self.kind != "qualify":
            raise ValueError("stage: only a qualifying can be a stage of a knockout")
        if self.run_interval_s is not None and (self.kind != "qualify" or self.stage is not None):
            raise ValueError("run_interval_s: single runs are a qualifying on its own (not yet a stage of a knockout)")
        if self.cut is not None and self.stage not in (1, 2):
            raise ValueError("cut: only stage 1 and stage 2 cut cars (the last stage ranks the ones left)")
        return self


class ClassIn(BaseModel):
    """A racing class of a multi-class race (endurance): the car models in it and its Balance of Performance. The LIST order is the speed order (the fastest class first)."""

    name: str = Field(min_length=1, max_length=12)
    _label_name2 = field_validator("name")(_label_field)
    models: list[str] = Field(min_length=1, max_length=20)
    ballast: int = Field(default=0, ge=0, le=10000)   # kg for every slot of these models whose own ballast is 0 (it wins over the session's general ballast)
    restrictor: int = Field(default=0, ge=0, le=100)  # %, same rule


class EnduranceIn(BaseModel):
    """The rules of the time at the wheel in a race with driver swaps (app/endurance.py). 0 = no such rule."""

    max_stint_min: int = Field(default=0, ge=0, le=720)    # most minutes a driver may stay in the car in one run
    min_drive_min: int = Field(default=0, ge=0, le=720)    # fewest minutes each driver of a car must have driven by the end of the race
    warn_before_min: int = Field(default=5, ge=1, le=60)   # the reminder to pit comes this long before the stint is over
    min_swaps: int = Field(default=0, ge=0, le=200)        # fewest driver swaps each shared car must have made by the end of the race
    late_join_min: int = Field(default=0, ge=0, le=1440)   # a car that was not in the race by this minute is not let in (a driver swap of a car that was, is)
    swap_fresh: bool = False                               # a driver swap hands the car over new (fuel, damage, tyres), not as the last driver left it
    long_pit_s: int = Field(default=0, ge=0, le=600)       # race: whoever gets into a car is held in the pits until this long after its driver left (app/longpit.py)


class SessionIn(BaseModel):
    """What the admin panel's "new session" form sends."""

    cuts_rule: CutRule | None = None
    drs_rule: DrsRule | None = None   # a manual session's DRS rules (app/live/drs.py); an event of a league uses the rulebook's
    name: str = Field(min_length=1, max_length=80)
    _label_name3 = field_validator("name")(_label_field)
    password: str = ""  # join password; "" = open
    admin_password: str | None = None  # None = keep the current one
    track: str
    track_config: str = ""
    _paths = field_validator("track", "track_config")(_segment)
    _plain = field_validator("password", "admin_password")(_no_control)
    _cars = field_validator("cars")(lambda v: [_segment(c) for c in v])
    cars: list[str] = []  # open slots are spread over these; ignored when `entries` is given
    max_clients: int = Field(default=10, ge=1, le=50)  # ...as is this: the entry list sets the slot count
    entries: list[EntryIn] = Field(default_factory=list, max_length=50)
    options: OptionsIn = Field(default_factory=OptionsIn)
    locked: bool = False  # only the Steam IDs in `entries` may join (LOCKED_ENTRY_LIST)
    pickup: bool = True  # drivers without a reserved slot pick a free one on joining
    welcome: str = Field(default="", max_length=2000)  # shown to a driver when joining (the session's rules, the league's link...)
    practice_min: int | None = Field(default=None, ge=0, le=UNLIMITED_MIN)   # minutes; UNLIMITED_MIN is «unlimited»
    qualify_min: int | None = Field(default=None, ge=0, le=UNLIMITED_MIN)
    race_laps: int | None = Field(default=None, ge=0, le=999)
    race_min: int | None = Field(default=None, ge=0, le=UNLIMITED_MIN)  # a timed race (endurance) instead of laps; not both; UNLIMITED_MIN = no end
    race_est_min: int | None = Field(default=None, ge=0, le=1440)  # how long a race BY LAPS lasts for the session clock of a stopped server (app/timeline.py): 0 = the default of 20 minutes; left out = the server keeps the one it has. Not sent to acServer
    car_counts: dict[str, Annotated[int, Field(strict=True, ge=0, le=MAX_SLOTS)]] | None = None   # open slots per model («5 of this, 2 of that»); then `cars` and `max_clients` follow from it. Ignored with `entries`
    car_counts_fixed: dict[str, Annotated[int, Field(strict=True, ge=1, le=MAX_SLOTS)]] | None = None   # which of the numbers the panel dealt were TYPED by the admin (the rest are shared out of the total): only the panel reads it back, nothing here acts on it. Kept with `entries` too (car_counts is not)
    pace_kmh: int | None = Field(default=None, ge=30, le=250)   # the speed the pace car leads at when this session names him (the same range as a VSC: PACE_MIN..PACE_MAX of app/live/racecontrol.py); None = 120. The director's own choice in the live panel stands over it
    pace_source: Literal["off", "bot", "real"] = "real"   # who is the pace car: "real" = the driver of `pace_steam_id` (a person, as always), "bot" = the pace bot of this server (ops/pace_bot.py; its SteamID is the manager's `pace_bot_steam_id`), "off" = nobody (the cautions run without a pace car). An older session without it is "real"
    pace_bot_car: str = Field(default="", max_length=80)   # the car of the pace bot (one of `cars`): one free slot of it is booked for the bot. "" = whatever free slot acServer gives it
    pace_steam_id: str | None = Field(default=None, pattern=r"^[0-9]{17}$")   # the pace car's driver (SteamID): named once when the server starts or the session is applied; the director can change it afterwards
    endurance: EnduranceIn | None = None   # the time-at-the-wheel rules of a race with driver swaps
    endurance_off: bool = False   # the endurance settings are kept but not applied (the panel's switch)
    team_cars: bool = False   # endurance, a league event: the roster drivers of one TEAM and car model share ONE car (a slot with all their Steam IDs, app/endurance.py share_cars)
    spectator_slots: int = Field(default=0, ge=0, le=20)   # endurance, a league event: the spectators (non_racing + in_pits) share this many slots instead of one each; 0 = one each
    setup_free: list[Literal["wings", "pressures", "tyres", "brakes", "diff", "dampers", "springs", "geometry", "arbs", "gears"]] | None = Field(default=None, max_length=10)   # endurance: what a teammate may change of the first driver's setup; None = wings, pressures, tyres
    classes: list[ClassIn] = Field(default_factory=list, max_length=6)   # multi-class race: model -> class, with the class's ballast / restrictor; the live board ranks each class apart (app/classes.py)
    ballast: int = Field(default=0, ge=0, le=10000)   # kg for every slot (open ones too) whose own ballast is 0: a driver's own value wins
    restrictor: int = Field(default=0, ge=0, le=100)   # % for every slot whose own restrictor is 0, same rule
    random_skins: bool = False   # each open slot (and each entry with no skin) gets a random skin of its car instead of the pack's first
    car_setups: dict[str, str] = {}   # model -> uploaded setup name, locked on that model's open slots (the league's roster slots get it too)
    variant: str = Field(default="", max_length=32)   # which variant folder («oval», «road»...) every car FAMILY of this session runs (app/carfamilies.py); one for the whole session. Ignored by cars that are not families
    category: str = Field(default="", max_length=64)  # applied event category for neutralization
    rulebook_revision: str | None = None  # SHA-256 of the applied document
    left_out: list[Annotated[str, Field(pattern=r"^\d{17}$")]] = Field(default_factory=list, max_length=200)   # a league session: Steam IDs of the roster taken out of THIS race only (they stay in the league)
    hot_league_id: int | None = None   # a league session loaded by hand, not scheduled (app/hotleague.py)
    hot_practice: bool = False          # ...its results are listed in the league without points, and the entry list stays open
    rulebook_league_id: int | None = None
    rulebook_event_id: int | None = None  # binds the snapshot to the scheduled event's results
    rulebook_snapshot: Rulebook | None = None  # versioned copy saved with the applied session
    nascar: NascarSessionIn | None = None  # armed only when ACSP announces a new race
    cuts_off: list[Literal["practice", "qualify", "race"]] = Field(default_factory=list, max_length=3)   # the sessions in which the track-limit cuts are not counted or shown at all (an `inherit` is the empty list; a rule of its own is `cuts_rule`)
    drs_off: bool = False   # no DRS in this session, whatever the server or the league say (DRS only exists in a race)
    rolling: Literal["off", "nascar", "f1"] | None = None   # how the RACE starts: off = standing start, nascar = a formation lap behind the pace car and the green on the line, f1 = formation lap, back to the grid, standing start. None = the old behaviour (NASCAR: rolling; the rest: standing). A NASCAR race is always rolling (see _nascar_is_rolling)
    race_wait_s: int = Field(default=60, ge=0, le=600)
    reversed_grid: int = Field(default=0, ge=-1, le=50)  # race grid: 0 as qualified, N = invert the first N, -1 = all
    loop: bool = True  # start over after the last session (practice -> qualify -> race -> practice ...)
    restart: bool = True
    sequence: list[SequenceStep] | None = Field(default=None, min_length=4, max_length=12)   # the sessions of the cycle when they are not just practice, qualify, race (e.g. P, Q, R1, intermediate practice, R2): installed in the running acServer at every start (app/sessionpatch.py)
    grid_from_qualify: bool = False   # a practice AFTER the qualifying, right before a race, arranges the grid: the race starts as the qualifying is classified on the site (clean laps) with the stewards' grid penalties applied (app/gridtimes.py)
    grid_from_race: int | None = Field(default=None, ge=-1, le=50)   # the grid of the race that follows an intermediate session comes from the race before it: 0 = as it finished (stewards' grid penalties applied), N = invert the first N, -1 = all; None = the director sets it by hand (app/gridtimes.py)

    @field_validator("car_setups")
    @classmethod
    def _setups_named(cls, v: dict[str, str]) -> dict[str, str]:
        for name in v.values():
            if not name:
                raise ValueError("car_setups: a setup name is empty")
            _setup_name(name)
        return v

    @model_validator(mode="after")
    def _sequence_fits_the_sections(self) -> SessionIn:
        if self.sequence is None:
            return self
        have = {"practice": bool(self.practice_min), "qualify": bool(self.qualify_min), "race": bool(self.race_laps or self.race_min)}
        for st in self.sequence:
            if not have[st.kind]:
                raise ValueError(f"sequence: there is a {st.kind} step but the session has no {st.kind} section (practice_min / qualify_min / race_laps / race_min)")
        if not any(st.kind == "race" for st in self.sequence):
            raise ValueError("sequence: it needs at least one race")
        races = [st for st in self.sequence if st.kind == "race"]
        if any(r.laps for r in races) and any(not r.laps for r in races):
            raise ValueError("sequence: the races are all by laps or all by time (Content Manager has one flag for the whole list)")
        if not self.nascar and not (self.race_laps and self.race_min) and bool(races[0].laps) != bool(self.race_laps):   # acServer's «Timed Race» flag is the base [RACE]'s, for every race of the list: a base by time under races by laps ended them after the first lap (TIME=0). The first race gives the base its mode and length
            self.race_laps, self.race_min = races[0].laps, races[0].time_min
        if self.reversed_grid:
            raise ValueError("sequence: acServer's own reversed grid does not work with a sequence (use grid_from_race)")
        stage_names = [st.name for st in self.sequence if st.stage is not None]
        others = [st.name for st in self.sequence if st.stage is None]
        if len(stage_names) != len(set(stage_names)) or set(stage_names) & set(others):
            raise ValueError("sequence: the steps of the knockout stages need names no other step has (each result file says which stage it is by that name)")
        stages = [st.stage for st in self.sequence if st.stage is not None]
        if stages and stages != list(range(1, len(stages) + 1)):
            raise ValueError("sequence: the knockout stages are 1, 2, 3 in that order, each once (the steps with a `stage`)")
        if stages and not any(st.kind == "race" for st in self.sequence[[st.stage for st in self.sequence].index(stages[-1]):]):
            raise ValueError("sequence: a race must come after the last knockout stage")
        return self

    @model_validator(mode="after")
    def _off_is_not_a_rule(self) -> SessionIn:
        self.cuts_off = list(dict.fromkeys(self.cuts_off))
        if self.cuts_rule is not None and "race" in self.cuts_off:
            raise ValueError("cuts_off: la carrera no puede tener cortes apagados y regla propia a la vez")
        if self.drs_rule is not None and self.drs_off:
            raise ValueError("drs_off: el DRS no puede estar apagado y tener regla propia a la vez")
        return self

    @model_validator(mode="after")
    def _nascar_is_rolling(self) -> SessionIn:
        if self.nascar and self.rolling not in (None, "nascar"):
            raise ValueError("rolling: una carrera NASCAR siempre es rolling start (nascar)")
        return self

    @model_validator(mode="after")
    def _classes_are_apart(self) -> SessionIn:
        names = [c.name.strip().lower() for c in self.classes]
        models = [m for c in self.classes for m in c.models]
        if len(set(names)) != len(names) or len(set(models)) != len(models):
            raise ValueError("classes: a class name and a car model belong to one class only")
        return self

    @model_validator(mode="after")
    def _has_cars(self) -> SessionIn:
        if self.entries:
            self.car_counts = None   # reserved slots say the cars one by one
        elif self.car_counts is not None:
            counts = {car: n for car, n in self.car_counts.items() if n}
            if not counts or sum(counts.values()) > MAX_SLOTS:
                raise ValueError(f"car_counts: at least one car, and {MAX_SLOTS} slots in total at most")
            self.car_counts, self.cars, self.max_clients = counts, list(counts), sum(counts.values())
        if not self.cars and not self.entries:
            raise ValueError("choose cars or fill the entry list")
        if self.race_laps and self.race_min:
            raise ValueError("a race is by laps or by time, not both")
        return self


class AppliedOut(ServerOut):
    restarted: bool


class WakeIn(BaseModel):
    mode: Literal["off", "window", "always"]


class WeatherEntryIn(BaseModel):
    """One weather of the plan, as in AC Server Manager's editor (app/live/weatherplan.py)."""

    type: int = Field(default=15, ge=0, le=32)          # WeatherFX type id: 15 clear, 7 rain, 8 heavy rain, 1 thunderstorm...
    duration_min: float = Field(default=0, ge=0, le=1440)   # real minutes before moving to the next one; 0 = until the session ends
    sessions: list[Literal["practice", "qualify", "race"]] = ["practice", "qualify", "race"]
    ambient: float = Field(default=20, ge=-10, le=50)
    road: float = Field(default=6, ge=-20, le=40)        # added to the ambient temperature
    ambient_var: float = Field(default=0, ge=0, le=20)
    road_var: float = Field(default=0, ge=0, le=20)
    wind_min: float = Field(default=0, ge=0, le=40)      # m/s
    wind_max: float = Field(default=0, ge=0, le=40)
    wind_dir: float = Field(default=0, ge=0, le=360)
    wind_dir_var: float = Field(default=0, ge=0, le=180)


class LiveWeatherIn(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    refresh_min: float = Field(default=10, ge=1, le=120)


class WeatherPlanIn(BaseModel):
    mode: Literal["entries", "live"] = "entries"        # entries: the list below per session; live: the real weather of `live` (lat, lon)
    entries: list[WeatherEntryIn] = Field(default=[], max_length=8)   # few changes: each one makes every client recompute clouds and rain (frame drops on weaker PCs)
    transition_s: float = Field(default=90, ge=20, le=900)          # each change is a smooth blend of this many seconds (long ones are gentler)
    update_s: float = Field(default=30, ge=5, le=120)               # seconds between commands to the clients
    live: LiveWeatherIn | None = None
    driving: Literal["real", "visual"] = "real"                    # visual: the weather is only seen (grip 100 %, no water on the track); real: it changes the grip
    timezone: str | None = Field(default=None, max_length=60)       # IANA zone of the track (e.g. Australia/Melbourne); None = from its geotags (app/live/tracktime.py)
    sun_angle: int | None = Field(default=None, ge=-80, le=80)      # sun position sent to CSP clients (0 = 13:00, 16 degrees per hour); None = the server's SUN_ANGLE

    @model_validator(mode="after")
    def _complete(self) -> WeatherPlanIn:
        if self.timezone:
            try:
                ZoneInfo(self.timezone)
            except (ZoneInfoNotFoundError, ValueError):
                raise ValueError("timezone: unknown IANA zone") from None
        if self.mode == "entries" and not self.entries:
            raise ValueError("entries: at least one weather")
        if self.mode == "live" and not self.live:
            raise ValueError("live: latitude and longitude are required")
        return self


class CspWeatherIn(BaseModel):
    current: int = Field(default=15, ge=0, le=32)
    upcoming: int | None = Field(default=None, ge=0, le=32)
    transition: float = Field(default=0, ge=0, le=1)
    ambient: float = Field(default=20, ge=-10, le=50)
    road: float = Field(default=22, ge=-10, le=70)
    grip: float = Field(default=1.0, ge=0.6, le=1.0)
    rain: float = Field(default=0, ge=0, le=1)
    wetness: float = Field(default=0, ge=0, le=1)
    water: float = Field(default=0, ge=0, le=1)


class LiveTimeIn(BaseModel):
    time: str = Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")   # the hour of the day to show now, in the track's local time


class CspExtraIn(BaseModel):
    text: str = Field(default="", max_length=6000)  # INI; "" removes it


class CspScriptsIn(BaseModel):
    hub: bool
    trainer: bool
    startlock: bool | None = None   # True (default): cars locked until the lights go out (START_RULE 0); False: the game's own START_RULE (1 teleport to the pits, 2 drive-through) applies and the gearbox is free 12 s before the lights; not sent = as it was
    nascar: bool | None = None   # the NASCAR caution banners of the hub (they load only when the session asks for NASCAR, see csp.nascar_requested); not sent = as it was


class LimitsIn(BaseModel):
    cpu_percent: int | None = Field(default=None, ge=10, le=800)   # 100 = one core; None = unlimited
    mem_mb: int | None = Field(default=None, ge=256, le=65536)     # None = unlimited


class ChatIn(BaseModel):
    message: str
    car_id: int | None = None  # None -> broadcast to everyone


class KickIn(BaseModel):
    driver_guid: str = Field(pattern=r"^\d{17}$")


class GridIn(BaseModel):
    """The starting order of the next race: Steam IDs, pole first (app/gridtimes.py). Drivers it does not name go last."""
    guids: list[Annotated[str, Field(pattern=r"^\d{17}$")]] = Field(min_length=1, max_length=100)


class SetSessionIn(BaseModel):
    index: int = Field(ge=0, le=11)   # the 12 slots of the grown acServer (app/sessionpatch.py MAX_SESSIONS); the server itself answers «out of bounds» past its real length
    name: str = Field(min_length=1, max_length=40)
    _label_name4 = field_validator("name")(_label_field)
    session_type: int = Field(ge=1, le=3)
    laps: int = Field(default=0, ge=0, le=999)
    time_min: int = Field(default=0, ge=0, le=1440)
    wait_s: int = Field(default=0, ge=0, le=600)


class AdminCommandIn(BaseModel):
    command: str  # e.g. "ballast 3 50", "restrict 3 10" -- console admin commands
