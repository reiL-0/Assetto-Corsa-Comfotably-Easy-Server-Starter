"""A league's rulebook: the penalties and scoring rules of one championship in one versioned, validated document (`Championship.rulebook`).

Until a league has one, its rulebook is *derived* from the three older columns (`points_system`, `penalties`, `auto_rules`), so nothing changes for it: `effective(c)` is
the only place that decides, and everything that needs a rule reads it from there. Setting a rulebook (PUT /championships/{id}/rulebook) makes it the source; from then on
the older columns are refused by PATCH (they would be ignored).

What is here is what the manager can apply today: the points table, the penalty catalogue and the track-cut detector. Sections arrive with the step that uses them (conduct
points, race control, scoring details: todo/rulebook-por-liga-diseno.md in the site repo); a new optional section does not change `schema_version`. Only what a result file can
show is a detector: contacts, "advantage" and "avoidable" are the stewards' judgement. `PRESETS` are templates to copy into a league, not rules that follow it around.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_serializer, model_validator

from app.ladder import check_step
from app.models import DEFAULT_POINTS_SYSTEM, Championship

SCHEMA_VERSION = 1


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Scoring(_Strict):
    table: list[int] = Field(default_factory=lambda: list(DEFAULT_POINTS_SYSTEM), max_length=100)   # points for 1st, 2nd...
    stage_points: list[int] = Field(default_factory=list, max_length=40)   # NASCAR: points for the 1st, 2nd... of the order at the end of every stage that is not the last ([] = none)
    min_laps_pct: int = Field(default=0, ge=0, le=100)   # a driver who completed fewer than this % of the winner's laps does not score (DNF); 0 = no minimum. Whoever drove no lap (DNS) never scores


class CatalogueItem(_Strict):
    """What a steward can pick. `value` is seconds: added to the race time (time), the stop (stopgo, max 60) or the time charged instead of a drive-through, which acServer cannot
    force (drivethrough). `conduct_points` is for the conduct ledger (a later step)."""

    key: str = Field(pattern=r"^[a-z0-9_-]{1,30}$")
    name: str = Field(min_length=1, max_length=40)
    kind: Literal["time", "stopgo", "drivethrough", "dsq"]
    value: int = Field(default=0, ge=0, le=3600)
    conduct_points: int = Field(default=0, ge=0, le=20)

    @model_validator(mode="after")
    def _value_fits_kind(self) -> CatalogueItem:
        if self.kind == "dsq" and self.value:
            raise ValueError("a disqualification takes no seconds")
        if self.kind != "dsq" and not self.value:
            raise ValueError("this penalty needs seconds")
        if self.kind == "stopgo" and self.value > 60:
            raise ValueError("a stop-and-go is at most 60 seconds")
        return self


class CutRule(_Strict):
    """Without ladder, retain legacy notices. With ladder (e.g. [0, 5, 5, 10]), every tolerance + 1 cuts completes a sanctioned round; the last step repeats.
    A step of 0 is a live drive-through (3 laps to serve it); one never served by the result is charged `dt_fixed_s` seconds instead.
    In ladder mode only tolerance and ladder set the rounds/seconds; cuts_per_step,
    step_seconds and max_seconds remain required for compatibility. Automatic seconds
    are capped by the same rulebook's neutralization.max_auto_time_penalty_s.
    """

    ladder: list[Annotated[int, AfterValidator(check_step)]] | None = Field(default=None, min_length=1, max_length=10)
    dt_fixed_s: int | None = Field(default=None, ge=1, le=600)   # None = 10 s
    tolerance: int = Field(default=0, ge=0, le=1000)
    cuts_per_step: int = Field(ge=1, le=100)
    step_seconds: int = Field(ge=1, le=60)
    max_seconds: int = Field(ge=1, le=600)


class GiveBackRule(_Strict):
    """The advantage gained off the track (app/live/giveback.py): a car that leaves the track and comes back in front of a car it was behind has `window_s` seconds to give the place back, or the race time
    grows by `seconds`. ON by default (that is what a league that never touched it gets); `enabled: false` switches it off for the league."""

    enabled: bool = True
    seconds: int = Field(default=5, ge=1, le=60)
    window_s: int = Field(default=30, ge=10, le=120)


class DrsRule(_Strict):
    """DRS in a race (app/live/drs.py). Off by default (`detectors.drs` is None). DRS is not allowed for `start_laps_off` laps after the start, `restart_laps_off` after each restart, while it rains
    (the weather signal, max of rain and wetness, went over `wet_on`; allowed again after `dry_confirm_s` seconds under `dry_below`) and under any caution. Using it then is ALWAYS a drive-through (3 laps to serve it),
    once per period; one never served costs `unserved_s` seconds on the result."""

    start_laps_off: int = Field(default=2, ge=0, le=20)
    restart_laps_off: int = Field(default=2, ge=0, le=10)
    penalty: Literal["dt"] = "dt"   # (only a drive-through; kept so a rule saved with it still reads)
    unserved_s: int = Field(default=10, ge=1, le=60)   # seconds on the result for a drive-through nobody served
    rain_disables: bool = True
    wet_on: float = Field(default=0.15, gt=0, le=1, allow_inf_nan=False)
    dry_below: float = Field(default=0.05, ge=0, lt=1, allow_inf_nan=False)
    dry_confirm_s: int = Field(default=30, ge=5, le=600)

    @model_validator(mode="after")
    def _hysteresis(self) -> DrsRule:
        if self.dry_below >= self.wet_on:
            raise ValueError("dry_below must be under wet_on")
        return self


def _without(d: dict, defaults: dict) -> dict:
    """A newer field at its default is left out of the dump: a rulebook that does not use it is the same document (and the same revision hash) as before the field existed."""
    return {k: v for k, v in d.items() if not (k in defaults and v == defaults[k])}


class BlueRule(_Strict):
    """The blue flag as a rule (app/live/flagpace.py, RaceControl.autoflags_tick). It shows only when the car behind has more PACE than the one it is about to lap (the median of its last `pace_laps` clean laps is at
    least `pace_margin_pct` % better; with no pace known there is no blue), and not in NASCAR. A driver who has not let it through after `yield_s` seconds commits one offence per appearance of the flag: the
    `ladder` gives the sanction of the n-th offence (0 = a drive-through, N = N seconds on the result; the last step repeats; empty = no sanction), and a drive-through nobody served costs `unserved_s` seconds.
    Only sanctions when the league set the blue flag to `live` (FlagsRule)."""

    yield_s: int = Field(default=15, ge=3, le=120)
    pace_margin_pct: float = Field(default=0.7, ge=0, le=10, allow_inf_nan=False)
    pace_laps: int = Field(default=3, ge=2, le=10)
    ladder: list[Annotated[int, AfterValidator(check_step)]] = Field(default_factory=lambda: [0, 5], max_length=10)
    unserved_s: int = Field(default=10, ge=1, le=60)
    mode: Literal["time", "corners", "laps"] = "time"   # what counts down the permission: `yield_s` seconds, `yield_corners` corners driven, `yield_laps` times over the line
    yield_corners: int = Field(default=3, ge=1, le=40)
    yield_laps: int = Field(default=1, ge=1, le=5)
    room_m: int = Field(default=0, ge=0, le=2000)   # > 0: once the count is over, the offence waits for a straight of at least this many metres (no room, no offence: Baku)

    @model_serializer(mode="wrap")
    def _legacy(self, handler):
        return _without(handler(self), {"mode": "time", "yield_corners": 3, "yield_laps": 1, "room_m": 0})


_Ladder = list[Annotated[int, AfterValidator(check_step)]]   # a sanction ladder: 0 = a drive-through, N = N seconds on the result; the last step repeats; empty = no sanction


class YellowRule(_Strict):
    """A yellow flag: no overtaking. Whoever passes owes the place for `window_s` seconds (app/live/nopass.py, the judge of the VSC/FCY); one who does not give it back commits an offence."""

    window_s: int = Field(default=15, ge=5, le=60)
    ladder: _Ladder = Field(default_factory=lambda: [0, 5], max_length=10)
    unserved_s: int = Field(default=10, ge=1, le=60)


class MeatballRule(_Strict):
    """ORANGE DISC: a car with mechanical damage of `damage_pct` % or more (read by the driver's own game and reported to the manager) must come into the pits within `pit_laps` laps, or it gets the black flag.
    `use_speed` adds the speed test (off by default): a car running under `slow_pct` % of the speed of the cars around it for `sustained_s` seconds counts too."""

    damage_pct: int = Field(default=60, ge=5, le=100)
    pit_laps: int = Field(default=2, ge=1, le=10)
    use_speed: bool = False
    slow_pct: int = Field(default=40, ge=10, le=80)
    sustained_s: int = Field(default=20, ge=5, le=120)


class BlackRule(_Strict):
    """BLACK AND WHITE then BLACK. Every sanction a driver earns in the race (from the flags, DRS, the cuts ladder) is a conduct offence: at `bw_at` of them the black-and-white flag warns him (no sanction), at `black_at` it is only
    written down (audit): the BLACK flag is never given by itself (nor by an orange disc or a red flag that was not obeyed), only the race director shows it. He must come into the pits within `pit_laps`
    laps or he is DISQUALIFIED from the race: out of the server, and he cannot come back to it."""

    bw_at: int = Field(default=3, ge=1, le=20)
    black_at: int = Field(default=6, ge=2, le=40)
    pit_laps: int = Field(default=3, ge=1, le=10)

    @model_validator(mode="after")
    def _order(self) -> BlackRule:
        if self.black_at <= self.bw_at:
            raise ValueError("black_at must be over bw_at")
        return self


class RedRule(_Strict):
    """RED flag: the director shows it and every car must come into the pit lane before it completes `laps` more lap(s) (by default: when it finishes the lap it is on); one that does not gets the BLACK flag."""

    laps: int = Field(default=1, ge=1, le=3)


class FlagsRule(_Strict):
    """The flags that need no director (app/live/autoflags.py): `live` decides and shows it to the driver (and sanctions); `off` does not even decide. There is no shadow mode: a rulebook saved with
    `shadow` (the old default) reads as `live`."""

    blue: Literal["off", "live"] = "live"
    danger: Literal["off", "live"] = "live"
    yellow: Literal["off", "live"] = "live"
    meatball: Literal["off", "live"] = "live"
    black: Literal["off", "live"] = "live"   # (black and white and black: one switch)
    red: Literal["off", "live"] = "live"

    @field_validator("*", mode="before")
    @classmethod
    def _no_shadow(cls, v):
        return "live" if v == "shadow" else v


class VscCfg(_Strict):
    """How a VSC / FCY is run on a SERVER: what the director's Lanzar buttons use when they say nothing, and what the automatic one uses (the director can still change the flag being run)."""
    vsc_kmh: int = Field(default=60, ge=30, le=250)
    fcy_kmh: int = Field(default=80, ge=30, le=250)
    grace_s: int = Field(default=20, ge=3, le=60)
    tolerance_kmh: int = Field(default=5, ge=0, le=30)
    penalty: Literal["none", "pits"] = "pits"   # who does not slow down: a drive-through, or only a note
    laps: int = Field(default=3, ge=1, le=5)   # laps to serve the drive-through
    warnings: int = Field(default=2, ge=1, le=5)   # red sectors in a row before the first breach
    severe_s: int = Field(default=10, ge=0, le=60)   # seconds on the result for the severe level; 0 = none


class PitCfg(_Strict):
    """The pit-lane speed rule of a SERVER (every track it runs): the limit, the km/h forgiven over it, and the punishment (0 = a drive-through, N = N seconds on the result)."""
    limit_kmh: int = Field(default=0, ge=0, le=300)   # 0 = no rule
    tolerance_kmh: int = Field(default=5, ge=0, le=30)
    penalty_s: int = Field(default=0, ge=0, le=60)


class MandatoryPitRule(_Strict):
    """The mandatory pit stop of a race (a server's or a league's choice, None = no rule): ONE stop in the pit box, with the car standing still, between `from_lap` and `to_lap` (the lap the car is on; 0 = to the
    end), in which it did what this rule asks: new tyres, fuel (at least `min_fuel_l` litres), and over the race two different compounds (F1). What the stop did comes from the driver's own hub (client
    evidence); that it STOPPED is the manager's own reading. Who has not made it when the window closes gets a drive-through (`unserved_s` on the result if he never serves it); a window that lasts to the
    flag ends in `unserved_s` on the result (there is no lap left to serve a drive-through)."""
    from_lap: int = Field(default=1, ge=1, le=1000)
    to_lap: int = Field(default=0, ge=0, le=1000)   # 0 = to the end of the race
    require_tyres: bool = True
    require_fuel: bool = False
    min_fuel_l: int = Field(default=0, ge=0, le=500)
    two_compounds: bool = False
    unserved_s: int = Field(default=30, ge=1, le=600)
    min_stops: int = Field(default=1, ge=1, le=50)    # endurance: this many valid stops (a shared car's count together)
    min_pit_s: int = Field(default=0, ge=0, le=600)   # a stop counts only if the car stood still at least this long

    @model_serializer(mode="wrap")
    def _legacy(self, handler):
        return _without(handler(self), {"min_stops": 1, "min_pit_s": 0})

    @model_validator(mode="after")
    def _window(self):
        if self.to_lap and self.to_lap < self.from_lap:
            raise ValueError("mandatory_pit: to_lap before from_lap")
        return self


class RequiredApps(_Strict):
    apps: list[str] = Field(min_length=1, max_length=10)
    mode: Literal["warn", "kick"] = "warn"

    @field_validator("apps")
    @classmethod
    def _apps(cls, apps):
        import re
        if len(set(apps)) != len(apps) or any(not re.fullmatch(r"(?:lua|python)/[A-Za-z0-9_-]{1,40}", app) for app in apps):
            raise ValueError("invalid or duplicate app name")
        return apps


class CautionCfg(_Strict):
    """The laps of a caution led by the pace car (NASCAR, or any yellow with a pace car): the pit lane opens after `pits_open_lap`; the automatic 'to go' comes once `min_laps` are done and the track is clear; if it is not clear by `max_laps` the director takes over."""
    min_laps: int = Field(default=2, ge=2, le=10)
    max_laps: int = Field(default=6, ge=2, le=15)
    pits_open_lap: int = Field(default=1, ge=0, le=9)   # the caution lap after which the pit lane opens (0 = the first crossing of the line, 1 = the first full lap); never after the "two to go"

    @model_validator(mode="after")
    def _ordered(self):
        if self.max_laps < self.min_laps:
            raise ValueError("max_laps must not be below min_laps")
        if self.pits_open_lap > self.min_laps - 1:
            raise ValueError("pits_open_lap must be at most min_laps - 1 (the pit lane opens no later than the \"two to go\")")
        return self


class Detectors(_Strict):
    cuts: CutRule | None = None   # None = off
    drs: DrsRule | None = None   # None = off
    blue: BlueRule = Field(default_factory=BlueRule)
    yellow: YellowRule = Field(default_factory=YellowRule)
    meatball: MeatballRule = Field(default_factory=MeatballRule)
    black: BlackRule = Field(default_factory=BlackRule)
    red: RedRule = Field(default_factory=RedRule)
    flags: FlagsRule = Field(default_factory=FlagsRule)
    give_back: GiveBackRule = Field(default_factory=GiveBackRule)
    vsc: VscCfg = Field(default_factory=VscCfg)
    pit: PitCfg = Field(default_factory=PitCfg)
    caution: CautionCfg = Field(default_factory=CautionCfg)
    mandatory_pit: MandatoryPitRule | None = None   # None = no mandatory stop
    required_apps: RequiredApps | None = None


class SlowCarRule(_Strict):
    pace_ratio: float = Field(default=0.6, gt=0, lt=1, allow_inf_nan=False)
    sustained_s: float = Field(default=8, ge=1, le=120)


class SpinRule(_Strict):
    resume_kmh: float = Field(default=30, ge=5, le=100)
    clear_s: float = Field(default=5, ge=1, le=60)
    stopped_s: float = Field(default=5, ge=1, le=120)
    escalate_s: float = Field(default=20, ge=0, le=300)   # (20 s: in the races of 2026-11 a stopped car rejoined or went to the pits well within it, and the director took most 8 s VSCs back at once) a car stopped this long on the track (not in the pits) brings the VSC / FCY the server selected (never before the stop is confirmed: `stopped_s`); 0 = never. Not the slow car: only a stopped one


class PileupRule(_Strict):
    cars: int = Field(default=3, ge=2, le=50)
    window_s: float = Field(default=10, ge=1, le=120)
    radius_m: float = Field(default=300, ge=20, le=5000)   # the stopped cars of a pile-up are this close to each other along the track (two spins far apart are two incidents); unknown length: not checked
    escalate_to: Literal["FCY"] = "FCY"


class SevereRule(_Strict):
    cars: int = Field(default=5, ge=2, le=50)
    escalate_to: Literal["SC"] = "SC"  # stored only; no SC implementation
    immobile_s: float = Field(default=60, ge=0, le=900)   # a car that stays stopped this long (it cannot move: stuck in the middle of the track) brings the safety car; 0 = never
    damage_pct: int = Field(default=80, ge=0, le=100)   # a stopped car whose own game reports this much damage (a wreck) brings the safety car at once; 0 = never


class Neutralization(_Strict):
    """Automatic incident escalation. Missing categories use default_mode; off does nothing."""

    mode: Literal["off", "shadow", "live"] = "live"   # (live by default, like every rule of a server: a rulebook that saved `off` or `shadow` keeps it)
    default_mode: Literal["VSC", "FCY"] = "VSC"
    mode_by_category: dict[Annotated[str, StringConstraints(max_length=64)], Literal["VSC", "FCY"]] = Field(default_factory=dict, max_length=100)
    max_auto_time_penalty_s: int = Field(default=10, ge=1, le=60)
    green_after_laps: int = Field(default=3, ge=1, le=10)   # (kept so saved rulebooks still validate: the VSC / FCY green is timed now, not counted in laps)
    green_clear_s: float = Field(default=10, ge=1, le=300)   # the track clear this long -> "VSC ENDING" ...
    green_countdown_s: float = Field(default=5, ge=0, le=60)   # ... and the green this much later, if the track is still clear
    arm_after_start_s: float = Field(default=3, ge=0, le=120)   # the race judges look at the track only this long after acServer's own start of the race (the lights): never on the grid
    pit_anchor_m: float = Field(default=10, ge=0, le=50)   # a car standing this close to a pit box (where a car appeared when it joined) is in the pits; 0 = only the hub's report
    green_max_wait_s: int = Field(default=600, ge=60, le=1800)
    green_max_extra_laps: int = Field(default=3, ge=0, le=10)
    slow_car: SlowCarRule = Field(default_factory=SlowCarRule)
    spin: SpinRule = Field(default_factory=SpinRule)
    pileup: PileupRule = Field(default_factory=PileupRule)
    severe: SevereRule = Field(default_factory=SevereRule)
    stale_telemetry_s: float = Field(default=1.5, gt=0, le=10)


OVERRIDE_SECTIONS: frozenset[str] = (frozenset(Detectors.model_fields) - {"required_apps"}) | {"neutralization"}


class Rulebook(_Strict):
    schema_version: Literal[1] = SCHEMA_VERSION
    neutralization: Neutralization = Field(default_factory=Neutralization)
    preset: str | None = None   # the template it was copied from, for the record
    scoring: Scoring = Field(default_factory=Scoring)
    catalogue: list[CatalogueItem] = Field(default_factory=list, max_length=50)
    detectors: Detectors = Field(default_factory=Detectors)
    overrides: list[str] | None = None   # sections this league fixes over the server's rules; None = legacy (any non-default detector + neutralization)

    @model_serializer(mode="wrap")
    def _legacy(self, handler):
        return _without(handler(self), {"overrides": None})

    @model_validator(mode="after")
    def _unique_keys(self) -> Rulebook:
        keys = [i.key for i in self.catalogue]
        if len(keys) != len(set(keys)):
            raise ValueError("the catalogue has a repeated key")
        return self

    @model_validator(mode="after")
    def _validate_overrides(self) -> Rulebook:
        if self.overrides is None:
            return self
        if len(self.overrides) != len(set(self.overrides)):
            raise ValueError("overrides has a repeated section")
        bad = [name for name in self.overrides if name not in OVERRIDE_SECTIONS]
        if bad:
            raise ValueError(f"unknown override section: {', '.join(bad)}")
        wanted = set(self.overrides)
        plain = Detectors()
        reset = {name: getattr(plain, name) for name in Detectors.model_fields if name not in wanted}
        if reset:
            self.detectors = self.detectors.model_copy(update=reset)
        if "neutralization" not in wanted:
            self.neutralization = Neutralization()
        return self


def from_legacy(c: Championship) -> Rulebook:
    """The rulebook of a league that has none: its three older columns, read as they have always been read."""
    return Rulebook(
        scoring=Scoring(table=list(c.points_system or [])),
        catalogue=[CatalogueItem(key=f"l{n}", name=p["name"], kind="dsq" if p.get("dsq") else "time", value=0 if p.get("dsq") else p["seconds"]) for n, p in enumerate(c.penalties or [])],
        detectors=Detectors(cuts=CutRule(**c.auto_rules) if c.auto_rules else None),
    )


def effective(c: Championship) -> Rulebook:
    return Rulebook.model_validate(c.rulebook) if c.rulebook else from_legacy(c)


def legacy_catalogue(rb: Rulebook) -> list[dict]:
    """The catalogue as the Sancionar panel and `add_penalty` have always read it ({name, seconds, dsq}), plus `kind` and `key`."""
    return [{"key": i.key, "name": i.name, "kind": i.kind, "seconds": i.value, "dsq": i.kind == "dsq"} for i in rb.catalogue]


# NASCAR Cup: 40 for the win, 35 for second and one less per place down to 1 for 36th and the rest of the field; stage points 10 down to 1 for the first ten at the end of each stage but the last
NASCAR_TABLE = [40, *range(35, 0, -1), 1, 1, 1, 1]
PRESETS: dict[str, Rulebook] = {
    "nascar-cup": Rulebook(preset="nascar-cup", scoring=Scoring(table=NASCAR_TABLE, stage_points=list(range(10, 0, -1)))),
    # From the VRL championship rulebook (July 2026), the base to calibrate against, not gospel: points for the top 10, the +5/+10/+15 s, drive-through (30 s charged),
    # stop & go 30 s and DSQ with their conduct points, and "more than 5 cuts = +5 s".
    "vrl-base": Rulebook(
        preset="vrl-base",
        scoring=Scoring(table=[25, 18, 15, 12, 10, 8, 6, 4, 2, 1]),
        catalogue=[
            CatalogueItem(key="limites-5", name="Límites de pista / toque leve", kind="time", value=5, conduct_points=1),
            CatalogueItem(key="evitable-10", name="Incidente evitable +10 s", kind="time", value=10, conduct_points=2),
            CatalogueItem(key="evitable-15", name="Incidente evitable +15 s", kind="time", value=15, conduct_points=2),
            CatalogueItem(key="drive-through", name="Drive-through", kind="drivethrough", value=30, conduct_points=3),
            CatalogueItem(key="stop-go-30", name="Stop & go 30 s", kind="stopgo", value=30, conduct_points=4),
            CatalogueItem(key="dsq", name="Descalificación", kind="dsq", conduct_points=9),
        ],
        detectors=Detectors(cuts=CutRule(tolerance=2, cuts_per_step=1, step_seconds=5, max_seconds=600, ladder=[0, 5, 5, 10])),
    ),
    # Server presets by category (a server picks one in /rules; a league may copy it): what changes is the automatic neutralization. Formula: VSC for a stopped car, as in F1; GT and WEC: full course yellow.
    "formula": Rulebook(preset="formula", neutralization=Neutralization(default_mode="VSC")),
    "gt": Rulebook(preset="gt", neutralization=Neutralization(default_mode="FCY")),
    "wec": Rulebook(preset="wec", neutralization=Neutralization(default_mode="FCY")),
}
