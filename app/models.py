from datetime import UTC, datetime

from sqlalchemy import JSON, Index, UniqueConstraint
from sqlmodel import Field, SQLModel


def _now() -> datetime:
    return datetime.now(UTC)


class User(SQLModel, table=True):
    __tablename__ = "users"

    id: int | None = Field(default=None, primary_key=True)
    steam_id: str | None = Field(default=None, unique=True, index=True)
    discord_id: str | None = Field(default=None, unique=True, index=True)  # linked through app/discord.py (OAuth2)
    timezone: str = "America/Mexico_City"  # IANA name; where a time has to be shown as local (everything stored is UTC), the browser sends its own via PATCH /auth/me
    username: str
    password_hash: str | None = None
    role: str = "driver"
    created_at: datetime = Field(default_factory=_now)


class Token(SQLModel, table=True):
    """Cookie sessions (login, expiring) and Bearer API tokens (never expire). Only the hash is stored."""

    __tablename__ = "tokens"

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    token_hash: str = Field(unique=True, index=True)
    name: str = "session"
    expires_at: datetime | None = None
    created_at: datetime = Field(default_factory=_now)


class Server(SQLModel, table=True):
    __tablename__ = "servers"
    __table_args__ = (Index("uq_servers_base_port", "base_port", unique=True),)   # a port block belongs to one server (db._m002 adds it to old databases)

    id: int | None = Field(default=None, primary_key=True)
    name: str
    base_port: int  # ports tcp/udp/http/plugin derived as base..base+2
    # server_cfg.ini as {SECTION: {KEY: value}}; entry_list.ini as [{CAR_0 fields}, ...]
    config: dict = Field(default_factory=dict, sa_type=JSON)
    entry_list: list = Field(default_factory=list, sa_type=JSON)
    welcome: str = ""  # text shown to a driver on joining (WELCOME_MESSAGE file); changes with each session
    weather_plan: dict | None = Field(default=None, sa_type=JSON)  # {steps: [[second, WeatherFX type]], transition_s, loop_s, ambient}: played to CSP clients (app/live/cspweather.py)
    csp_extra: str = ""  # Custom Shaders Patch extra options (INI) hidden at the end of the welcome message (app/csp.py); kept across sessions
    csp_off: str = ""  # OPR CSP scripts switched off for this server, "hub,trainer" ("" = all on, also on a server made later; app/csp.py `extra_for`)
    session: dict | None = Field(default=None, sa_type=JSON)  # the last servers.SessionIn applied (no admin password): what the panel edits and the calendar starts from
    rules: dict | None = Field(default=None, sa_type=JSON)  # the server's own race rules (app/league.py `server_detectors`): {preset: a rulebook preset name | None, detectors: {only what this server changed}}; never rewritten by an apply
    integrity: str = "warn"  # off | warn | require: what to do when the content differs from its seal (app/integrity.py)
    integrity_extras: bool = False  # also verify the sealed extras (plugins, other files) before starting
    anchor_index: int | None = None  # the last session start seen (app/timeline.py): which session...
    anchor_at: float | None = None   # ...and when it started (unix s); the session clock runs from here even when the server is off
    cpu_limit: int | None = None  # CPU quota of this server in % of one core (100 = one core); None = unlimited (supervisor.limit_prefix)
    mem_limit_mb: int | None = None  # RAM cap in MB (the kernel kills the server above it); None = unlimited
    stewards: str = "shadow"  # off | shadow: the automatic stewards (app/stewards) only record incidents, they never punish (phase 0)
    wake: str = "always"  # when a player trying to join a stopped server starts it: off | window (inside an event's window) | always
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class ContentBlob(SQLModel, table=True):
    """A car or track folder known by the SHA-256 of its files (app/catalog.py): stored once, however many holders have it."""

    __tablename__ = "content_blobs"

    hash: str = Field(primary_key=True)
    kind: str  # car | track
    name: str  # the folder name AC looks for
    size: int = 0
    files: int = 0
    source_url: str = ""  # the modder's official page, shown to players as «Descargar» (we never serve the files)
    created_at: datetime = Field(default_factory=_now)


class ContentHolder(SQLModel, table=True):
    """Who has a blob enabled and on what basis. A rights claim against one holder revokes only that row; the file stays while another holder is active."""

    __tablename__ = "content_holders"

    id: int | None = Field(default=None, primary_key=True)
    hash: str = Field(index=True)
    holder: str = Field(index=True)  # tenant id; "league" for the content of our own league
    uploaded_by: str = ""
    attested_at: datetime | None = None  # when they declared they hold the licence (uploading counts)
    status: str = "active"  # active | revoked | disputed | superseded (the holder uploaded a newer version under the same name)
    note: str = ""
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class BlockedHash(SQLModel, table=True):
    """A file removed for everyone after a rights claim against the file itself; re-uploading it is refused."""

    __tablename__ = "blocked_hashes"

    hash: str = Field(primary_key=True)
    reason: str = ""
    blocked_at: datetime = Field(default_factory=_now)


class CatalogEvent(SQLModel, table=True):
    """Audit trail of the catalog: who did what to which file, when and why."""

    __tablename__ = "catalog_events"

    id: int | None = Field(default=None, primary_key=True)
    at: datetime = Field(default_factory=_now)
    actor: str = ""
    action: str  # upload | scan | source | revoke | dispute | restore | block | unblock | proof | purge
    hash: str = ""
    holder: str = ""
    detail: str = ""


class Event(SQLModel, table=True):
    """A saved session ("preset"): the new-session form's contents under a title, ready to run on any server."""

    __tablename__ = "events"

    id: int | None = Field(default=None, primary_key=True)
    title: str
    notes: str = ""
    data: dict = Field(default_factory=dict, sa_type=JSON)  # a servers.SessionIn, as JSON
    league_id: int | None = None  # the league whose roster is this event's closed entry list when it runs (app/league.py); None = the entries saved in `data`
    count_only_league_id: int | None = None  # the league whose results get this event's result WITHOUT points and without locking the entry list (a practice); never together with league_id
    is_default: bool = False  # the preset a new calendar event starts from; at most one (events.set_default)
    derived: bool = False  # made by the website's calendar sync for one calendar event, not a preset an admin edits
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class ContentSeal(SQLModel, table=True):
    """The approved MD5s of what acServer verifies for a car / track / the system, or of an extra file or folder (app/integrity.py)."""

    __tablename__ = "content_seals"

    key: str = Field(primary_key=True)  # system | track:<track>:<layout> | car:<car> | extra:<path>
    files: dict = Field(default_factory=dict, sa_type=JSON)  # relative path -> md5
    sealed_at: datetime = Field(default_factory=_now)
    sealed_by: str = ""


class Schedule(SQLModel, table=True):
    """A saved event set to start on a server at a given time, with Discord reminders before it (app.schedule)."""

    __tablename__ = "schedules"

    id: int | None = Field(default=None, primary_key=True)
    event_id: int
    server_id: int
    start_at: float = Field(index=True)  # unix seconds, UTC
    reminders: list[int] = Field(default_factory=lambda: [60, 10], sa_type=JSON)  # minutes before start_at
    sent: list[int] = Field(default_factory=list, sa_type=JSON)  # the reminders already posted
    info: str = ""  # free text added to this schedule's Discord messages (server address, session times...)
    notes: str = ""  # the "Notas" section of the sign-up announcement only (download links, who it is for, rules)
    duration_min: int | None = None  # how long the event lasts; the server is stopped when it is over (None = idle stop only)
    loaded: bool = False  # the event's session is already on the server (a player woke it early, or it started)
    end_warned: bool = False  # the "ends in 5 minutes" chat message went out
    rsvp_message: str | None = None  # id of the bot's announcement in ACM_DISCORD_CHANNEL (reactions = sign-ups)
    rsvp_text: str = ""  # the text that message shows now; it is edited only when this changes
    state: str = "pending"  # pending | running (started, waiting for its end) | done | failed | missed
    result: str = ""  # why it failed / was missed
    rulebook_snapshot: dict | None = Field(default=None, sa_type=JSON)  # the rules frozen when this run's event was applied to the server: its results are counted under them (NULL = an older row)
    created_at: datetime = Field(default_factory=_now)


class Setting(SQLModel, table=True):
    """Small admin-edited settings kept in the database (one row per key). Keys: `announcement` (app/announcement.py)."""

    __tablename__ = "settings"

    key: str = Field(primary_key=True)
    value: dict = Field(default_factory=dict, sa_type=JSON)


class Ban(SQLModel, table=True):
    """A Steam ID that may not stay on any server: kicked the moment it connects (app/bans.py)."""

    __tablename__ = "bans"

    guid: str = Field(primary_key=True)  # SteamID64
    name: str = ""  # who it was when banned
    reason: str = ""
    created_by: str = ""
    created_at: datetime = Field(default_factory=_now)


class Rsvp(SQLModel, table=True):
    """One Discord user's answer to a schedule's announcement, read from their reactions (schedule._rsvp)."""

    __tablename__ = "rsvps"

    schedule_id: int = Field(primary_key=True)  # no FK: schedule.delete removes the rows itself
    discord_id: str = Field(primary_key=True)
    user_id: int | None = Field(default=None, foreign_key="users.id", index=True)  # the linked account, None while the Discord user has not linked one
    status: str  # yes | maybe | no


class Penalty(SQLModel, table=True):
    """A steward's decision on one driver in one result file. The result file itself is never edited:
    penalties are applied when it is read (app.results.apply_penalties)."""

    __tablename__ = "penalties"

    id: int | None = Field(default=None, primary_key=True)
    server_id: int = Field(index=True)
    filename: str = Field(index=True)  # result JSON under data/instances/<server_id>/results/
    driver_guid: str
    kind: str  # time | position | dsq | grid | points
    value: int = 0  # time: ms added; position / grid: places lost; points: championship points taken; dsq: unused
    reason: str
    created_by: str = ""
    created_at: datetime = Field(default_factory=_now)
    auto_key: str | None = None  # set on the penalties the automatic stewards create (app/stewards/auto.py): one per (file, driver, key), so counting a file twice never doubles it
    dismissed: bool = False  # a steward withdrew an automatic penalty: the row stays so it is not created again, and the result ignores it


class CutDue(SQLModel, table=True):
    """A completed live cut round, awaiting its race result."""

    __tablename__ = "cut_dues"
    __table_args__ = (Index("ux_cut_dues_round", "server_id", "session_key", "driver_guid", "round", unique=True),)

    id: int | None = Field(default=None, primary_key=True)
    server_id: int = Field(index=True)
    session_key: str
    driver_guid: str
    round: int
    seconds: int
    ts: float
    state: str = "due"


class DrsDue(SQLModel, table=True):
    """DRS used while it was off (app/live/drs.py): the driver owes a drive-through; `seconds` is what the result charges when it was never served. Written when it happens (`state` due), marked `served` when a pit-lane
    pass after it is seen; the first Race result counted after `ts` turns a still-due one into a time `Penalty` (app/stewards/auto.py `drs_penalties`). One per (server, session, driver, DRS-off period)."""

    __tablename__ = "drs_dues"
    __table_args__ = (Index("ux_drs_dues_period", "server_id", "session_key", "driver_guid", "period", unique=True),)

    id: int | None = Field(default=None, primary_key=True)
    server_id: int = Field(index=True)
    session_key: str
    driver_guid: str
    period: int   # the DRS-off period (`Drs.window`): one offence per driver in each
    seconds: int
    ts: float
    state: str = "due"  # due | served | applied | expired (its race was counted without the driver)


class FlagDue(SQLModel, table=True):
    """A sanction for ignoring a flag (app/live/racecontrol.py, `kind`: blue). `seconds` is what the result charges: the ladder step, or the rule's `unserved_s` for a drive-through step. `dt` rows are marked `served`
    by a pit-lane pass after them and then cost nothing; the first Race result counted after `ts` turns every still-due one into a time `Penalty` (app/stewards/auto.py `flag_penalties`). `seq` = the n-th offence of
    that driver and kind in the session."""

    __tablename__ = "flag_dues"
    __table_args__ = (Index("ux_flag_dues_seq", "server_id", "session_key", "driver_guid", "kind", "seq", unique=True),)

    id: int | None = Field(default=None, primary_key=True)
    server_id: int = Field(index=True)
    session_key: str
    driver_guid: str
    kind: str
    seq: int
    seconds: int
    ts: float
    state: str = "due"  # due | served | applied | expired (its race was counted without the driver)


class GiveBackDue(SQLModel, table=True):
    """A driver who gained places off the track and did not give them back (app/live/giveback.py): written when the time to give them back is up, or when a steward sanctions it at once. The result of the race is
    not there yet while it happens, so the penalty waits here: the first Race result of the server counted after `ts` turns it into a time `Penalty` (app/stewards/auto.py `give_back_penalties`)."""

    __tablename__ = "give_back_dues"

    id: int | None = Field(default=None, primary_key=True)
    server_id: int = Field(index=True)
    driver_guid: str
    driver_name: str = ""
    ts: float  # unix seconds
    seconds: int  # what the league's rule says it costs
    creditors: str = ""  # who was owed the places, for the reason of the penalty
    state: str = "due"  # due | applied | expired (its race was counted without the driver)
    created_by: str = "auto"


class LiveDue(SQLModel, table=True):
    """A time penalty the director gives from the live table (app/racecontrol.py `add_penalty`, kind `time`; later also the stop and go that was not served). The result of the race is not there yet while it
    happens, so it waits here: the first Race result of the server counted after `ts` turns it into a time `Penalty` with the director's name and seconds, uncapped (app/stewards/auto.py `live_penalties`)."""

    __tablename__ = "live_dues"

    id: int | None = Field(default=None, primary_key=True)
    server_id: int = Field(index=True)
    driver_guid: str
    driver_name: str = ""
    ts: float  # unix seconds
    kind: str = "time"  # time (the director's +N s) | stopgo (a stop and go that was never served)
    seconds: int
    reason: str = ""
    created_by: str = ""
    state: str = "due"  # due | applied | expired (its race was counted without the driver)


class NeutralDue(SQLModel, table=True):
    """A time penalty of a VSC / FCY (app/live/racecontrol.py `_queue_neutral_due`): the severe level of a VSC by sectors, or an FCY whose delta was still negative when the green came. The result of the race
    is not there yet while it happens, so it waits here: the first Race result of the server counted after `ts` turns the dues of each driver into ONE time `Penalty` on that result
    (app/stewards/auto.py `neutral_penalties`). One row per (server, flag, driver, level): saving it again is harmless."""

    __tablename__ = "neutral_dues"
    __table_args__ = (UniqueConstraint("server_id", "flag_id", "driver_guid", "level"),)

    id: int | None = Field(default=None, primary_key=True)
    server_id: int = Field(index=True)
    flag_id: int  # the VSC / FCY it belongs to (RaceControl.vsc_id)
    driver_guid: str
    driver_name: str = ""
    ts: float  # unix seconds
    kind: str  # vsc | fcy
    level: int  # 2 = the severe level of a VSC; 0 = the check of an FCY at the green
    seconds: int
    reason: str = ""
    state: str = "due"  # due | applied | expired (its race was counted without the driver)


class Notice(SQLModel, table=True):
    """A warning for the race director: something in a counted result that may deserve a penalty (app/stewards/auto.py). Nothing is applied until a steward
    confirms it (it becomes a `Penalty`) or dismisses it; closing the result deletes what is left (app/penalties.py)."""

    __tablename__ = "penalty_notices"
    __table_args__ = (UniqueConstraint("server_id", "filename", "driver_guid", "kind"),)   # one warning per driver and reason in a file

    id: int | None = Field(default=None, primary_key=True)
    server_id: int = Field(index=True)
    filename: str = Field(index=True)
    driver_guid: str
    kind: str  # why: cuts
    penalty_kind: str = "time"  # what the penalty would be (a Penalty.kind)
    value: int = 0  # as stored in Penalty.value (time: ms)
    reason: str
    created_at: datetime = Field(default_factory=_now)


class ResultClose(SQLModel, table=True):
    """The race director closed this result: its warnings are gone and it takes no more penalties."""

    __tablename__ = "result_closes"

    server_id: int = Field(primary_key=True)
    filename: str = Field(primary_key=True)
    closed_by: str = ""
    closed_at: datetime = Field(default_factory=_now)


class Incident(SQLModel, table=True):
    """Something a driver did that the automatic stewards flagged (app/stewards). Append-only record; in shadow mode it is only evidence."""

    __tablename__ = "incidents"

    id: int | None = Field(default=None, primary_key=True)
    server_id: int = Field(index=True)
    ts: float = Field(index=True)  # epoch seconds
    session_type: int | None = None  # ACSP: 1 practice, 2 qualifying, 3 race
    session_name: str = ""
    session_ms: int = 0  # how long the session had run (LiveBoard.elapsed_ms)
    kind: str  # wall | contact | cuts
    car_id: int
    driver_guid: str | None = None
    driver_name: str = ""
    other_guid: str | None = None  # contact only
    other_name: str = ""
    speed: float = 0.0  # impact speed as acServer reports it (wall, contact)
    value: int = 0  # cuts: how many in the lap
    world_pos: list = Field(default_factory=list, sa_type=JSON)
    fault_guid: str | None = None  # contact only: who the heuristic blames (None = no clear fault); a suggestion for the stewards, never a verdict
    evidence: dict = Field(default_factory=dict, sa_type=JSON)  # contact only: both cars' last position/velocity and the reason for the suggestion


class Activity(SQLModel, table=True):
    """What happened on the servers, for the metrics panel. Append-only; history cannot be rebuilt, so it starts
    accumulating from the day this exists. kinds: join, leave, lap, session, online (a sample of how many are on
    track, one a minute), server_start, server_stop, server_crash, import_ok, import_error, http_5xx."""

    __tablename__ = "activity"

    id: int | None = Field(default=None, primary_key=True)
    ts: float = Field(index=True)  # epoch seconds
    server_id: int = 0
    kind: str = Field(index=True)
    guid: str | None = None
    name: str | None = None  # driver / session / reason / path, depending on the kind
    car: str | None = None
    track: str | None = None
    value: float | None = None  # lap ms, players online, exit code, http status...
    cuts: int | None = None  # lap rows: track cuts in that lap (0 = valid); None for laps logged before this existed


DEFAULT_POINTS_SYSTEM = [25, 18, 15, 12, 10, 8, 6, 4, 2, 1]


class Championship(SQLModel, table=True):
    __tablename__ = "championships"

    id: int | None = Field(default=None, primary_key=True)
    name: str
    points_system: list[int] = Field(default_factory=lambda: list(DEFAULT_POINTS_SYSTEM), sa_type=JSON)
    practice_required: bool = False  # a roster driver needs `practice_laps` valid laps in the last `practice_days` days to be on the entry list (app/league.py)
    practice_laps: int = 5
    practice_days: int = 7
    rulebook: dict | None = Field(default=None, sa_type=JSON)  # the league's versioned rulebook (app/rulebook.py); None = derived from the three older columns below
    auto_rules: dict | None = Field(default=None, sa_type=JSON)  # automatic time penalties for track cuts in a counted Race: {cuts_per_step, step_seconds, max_seconds}; None = off (app/stewards/auto.py)
    penalties: list | None = Field(default=None, sa_type=JSON)  # the league's catalogue: [{name, seconds, dsq}]; the steward picks from it (app/penalties.py)
    car_setups: dict | None = Field(default=None, sa_type=JSON)  # (None = none) the league's rule {car model: uploaded setup name}: every driver of that car runs it unless their own `fixed_setup` says otherwise
    requirements: dict | None = Field(default=None, sa_type=JSON)  # what players must install for THIS league ({csp_build, items}); None = the global list (app/requirements.py)
    created_at: datetime = Field(default_factory=_now)
    archived_at: datetime | None = None  # set ONCE by app/archive.py when the league ends: its results are summarised into ChampionshipArchive and the fine detail is deleted; None = running
    archived_by: str = ""


class ChampionshipArchive(SQLModel, table=True):
    """What is kept of a league once it is archived (app/archive.py): the final standings and, per counted result, the classification, points, best laps and the
    penalties with their reason. `data` is versioned JSON; no laps, no cuts, no incidents. The standings of an archived league are read from here."""

    __tablename__ = "championship_archive"

    championship_id: int = Field(primary_key=True, foreign_key="championships.id")
    archived_at: datetime = Field(default_factory=_now)
    archived_by: str = ""
    data: dict = Field(default_factory=dict, sa_type=JSON)


class LeagueMember(SQLModel, table=True):
    """A driver on a league's roster, identified by Steam ID. The roster is the closed entry list of the league's races."""

    __tablename__ = "league_members"

    championship_id: int = Field(primary_key=True, foreign_key="championships.id")
    guid: str = Field(primary_key=True)  # SteamID64
    name: str = ""  # shown on the entry list
    team: str = ""
    car: str = ""  # preferred car model; the event's first car when it is not among the event's cars
    skin: str = ""  # folder name of the skin this driver runs ("" = the car's first); only used with their own `car`
    fixed_setup: str = ""  # an uploaded setup (/content/setups, name without .ini) locked for this driver; "" = the league's rule for the car (Championship.car_setups)
    exempt: bool = False  # an admin lets this driver in whatever the practice requirement says
    non_racing: bool = False  # a car that is on the server but does not race (safety car, race director, caster): ignored by the grid penalty, the practice requirement and the standings
    in_pits: bool = False  # with non_racing: race director / caster, who are not on the track (spectator slot, they start in the pits); False = the pace car, which starts in front of the grid
    number: str = ""  # the driver's number, 0 to 3 ASCII digits as text ("07" and "7" differ; "" = none): shown on the standings board
    elo_exempt: bool = False  # an invited driver: an ELO / safety rating requirement to get in will not apply to them (no such requirement exists yet). Not `exempt`, which is the practice one


class LeagueSuspension(SQLModel, table=True):
    """A suspension or ban of one driver from a league's races (app/league.py). kinds: ban (until lifted), time (until `until`),
    races (out of the next `races_left` league races), qualy (no qualifying for `races_left` races: kicked while the server is in
    qualifying, so they start last), grid (`places_left` places lost on the grid, counted from where they qualified)."""

    __tablename__ = "league_suspensions"

    id: int | None = Field(default=None, primary_key=True)
    championship_id: int = Field(foreign_key="championships.id", index=True)
    guid: str = Field(index=True)
    name: str = ""
    kind: str
    until: float | None = None
    races_left: int = 0
    places_left: int = 0
    reason: str = ""
    created_by: str = ""
    created_at: datetime = Field(default_factory=_now)
    active: bool = True  # False once lifted or used up
    served: list = Field(default_factory=list, sa_type=JSON)  # qualifying result files already turned into a grid penalty


class ChampionshipEvent(SQLModel, table=True):
    __tablename__ = "championship_events"

    id: int | None = Field(default=None, primary_key=True)
    championship_id: int = Field(foreign_key="championships.id", index=True)
    server_id: int
    filename: str  # result JSON under data/instances/<server_id>/results/
    session_type: str | None = None  # "Race" (scores) or "Qualify" (feeds the grid penalties); None = added by hand, read as it is
    event_id: int | None = None  # the saved event whose run produced it (counted automatically, league.count_results); None = added by hand
    rulebook_snapshot: dict | None = Field(default=None, sa_type=JSON)  # frozen when this result is attached; NULL = legacy
    scores: bool = True  # False = shown in the league's results but adds nothing to its table (a practice); the admin can flip it
    created_at: datetime = Field(default_factory=_now)


class PracticeKeep(SQLModel, table=True):
    """What the practice of a server had when it was stopped for idleness (app/practicekeep.py): the best laps of the drivers and the grip of the dynamic track.
    One row per server; it lives until another kind of session starts or a new set-up is applied."""
    __tablename__ = "practice_keep"

    server_id: int = Field(primary_key=True)
    grip: float | None = None   # grip_level of the last practice lap, 0..1
    drivers: list = Field(default_factory=list, sa_type=JSON)   # [{guid, name, model, skin, best_ms, best_valid_ms, laps, valid_laps}]


class GridOrder(SQLModel, table=True):
    """The starting order the director wants for the next race of a server (app/gridtimes.py): Steam IDs, pole first. One row per server; it is deleted when a race begins (that race used it)
    or by the director. It lives in the database so that a manager or server restart does not lose it: a driver who leaves and comes back keeps his place, a new one goes last."""
    __tablename__ = "grid_orders"

    server_id: int = Field(primary_key=True)
    guids: list = Field(default_factory=list, sa_type=JSON)
    source: str = ""   # who or what set it (a username, or what computed it)
    created_at: datetime = Field(default_factory=_now)


class KnockoutCycle(SQLModel, table=True):
    """The knockout qualifying (Q1, Q2, Q3) of a server that is being played (app/knockoutlive.py): who ran Q1, who came in later (in the order they came), and the result file of each stage as it ended.
    One row per server, replaced when Q1 starts and deleted when the race begins. In the database, not in memory, so a manager restart in the middle of Q2 loses nothing, and a driver who leaves and comes back
    is still who he was (everything is by Steam ID)."""
    __tablename__ = "knockout_cycles"

    server_id: int = Field(primary_key=True)
    data: dict = Field(default_factory=dict, sa_type=JSON)   # {"id": started_at, "entrants": [guid], "late": [guid], "stages": {"1": result filename, ...}}


class PitLimit(SQLModel, table=True):
    """The pit-lane speed limit of a track layout (migrated to the server rules by migration 17: app/db.py `_m017_pit_rule_per_server`): set by the director for the track, 0/absent = no rule. A car reported over `limit_kmh + tolerance_kmh` is sanctioned: `penalty_s` 0 = a drive-through,
    N = N seconds on the race result."""
    __tablename__ = "pit_limits"

    track: str = Field(primary_key=True)
    track_config: str = Field(default="", primary_key=True)
    limit_kmh: int
    tolerance_kmh: int = 5
    penalty_s: int = 0


class VscRef(SQLModel, table=True):
    """The reference lap of the VSC (app/vscrefs.py): the best clean lap of a car model on a track layout, from any session of this manager: ONE row per combination (the fastest). The VSC's minimum sector
    times are a factor of it."""
    __tablename__ = "vsc_refs"

    track: str = Field(primary_key=True)
    track_config: str = Field(default="", primary_key=True)   # "" = the track has no layouts
    car_model: str = Field(primary_key=True)
    lap_s: float
    sectors: list = Field(default_factory=list, sa_type=JSON)   # the N sector times of that lap, in seconds
    recent_laps: list = Field(default_factory=list, sa_type=JSON)   # the last clean laps of this combination, [[lap s, [the N sector times s]], ...]: the reference is the quickest of them that is no outlier (app/live/sectors.py `reference`)
    set_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class TrackRecord(SQLModel, table=True):
    """The best valid lap (no cuts) of a driver on a track layout with a car, from any session of any server of this manager (app/records.py)."""
    __tablename__ = "track_records"

    track: str = Field(primary_key=True)
    track_config: str = Field(default="", primary_key=True)   # "" = the track has no layouts
    car_model: str = Field(primary_key=True)
    guid: str = Field(primary_key=True)
    name: str = ""
    best_ms: int
    set_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    s1_ms: int | None = None   # the three sectors of THAT lap (None: the board had no split for it, or the record is older than they were kept)
    s2_ms: int | None = None
    s3_ms: int | None = None


class TrackShape(SQLModel, table=True):
    """The line of a track layout and its corners, from the quickest clean lap seen on it (app/live/trackshape.py). A new table: create_all makes it."""
    __tablename__ = "track_shapes"

    track: str = Field(primary_key=True)
    track_config: str = Field(default="", primary_key=True)
    lap_ms: int
    points: str = "[]"    # JSON [[x, z], ...]: 500 points along the lap (world metres)
    corners: str = "[]"   # JSON [{name, x, z, spline, dir}]
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
