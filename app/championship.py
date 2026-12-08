"""Championship engine: counts Race results into points standings.

A championship just points at a set of already-written result files
(one per counted race); standings are computed on read, not stored.
"""

from __future__ import annotations

from collections import Counter

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlmodel import select

from app import content, requirements
from app.db import SessionDep
from app.leaguelock import serialized
from app.models import DEFAULT_POINTS_SYSTEM, Championship, ChampionshipArchive, ChampionshipEvent, Event, LeagueMember, LeagueSuspension, Schedule, Server, ResultClose
from app.results import aged_out, apply_penalties, join_guids_for, non_racing_for, parse_result_file, penalties_for
from app.rulebook import PRESETS, Rulebook, effective
from app.schemas.servers import _folder_name, _setup_name
from app.stewards.auto import _event_rules, cut_drafts, ladder_drafts
from app.servers import result_path

router = APIRouter(prefix="/championships", tags=["championships"])


class PenaltyItem(BaseModel):
    """One entry of a league's penalty catalogue: what a steward can pick. Time is added to the race time; `dsq` disqualifies."""

    name: str = Field(min_length=1, max_length=40)
    seconds: int = Field(default=0, ge=0, le=3600)
    dsq: bool = False

    @model_validator(mode="after")
    def _does_something(self) -> PenaltyItem:
        if not self.dsq and not self.seconds:
            raise ValueError("a penalty needs seconds or dsq")
        return self


class AutoRules(BaseModel):
    """Automatic time penalty for track cuts in a counted Race (app/stewards/auto.py): every `cuts_per_step` cuts add `step_seconds`, up to `max_seconds`."""

    cuts_per_step: int = Field(ge=1, le=100)
    step_seconds: int = Field(ge=1, le=60)
    max_seconds: int = Field(ge=1, le=600)


class ChampionshipIn(BaseModel):
    name: str
    points_system: list[int] = list(DEFAULT_POINTS_SYSTEM)
    practice_required: bool = False  # roster drivers need valid practice laps to be on the entry list (app/league.py)
    practice_laps: int = Field(default=5, ge=1, le=999)
    practice_days: int = Field(default=7, ge=1, le=60)
    penalties: list[PenaltyItem] = []
    auto_rules: AutoRules | None = None  # None = no automatic penalties
    car_setups: dict[str, str] | None = None  # {car model: uploaded setup name}: the league's setup rule per car (the roster can override it per driver)

    @field_validator("car_setups")
    @classmethod
    def _setups_ok(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        for car, name in (v or {}).items():
            _folder_name(car)
            if not car or not name:
                raise ValueError("car_setups: a car and a setup name for each")
            _setup_name(name)
        return v


def _get(sess: SessionDep, championship_id: int) -> Championship:
    c = sess.get(Championship, championship_id)
    if not c:
        raise HTTPException(404, "championship not found")
    return c


def get_open(sess: SessionDep, championship_id: int) -> Championship:
    """The league for a CHANGE: an archived league (app/archive.py) is history and takes none."""
    c = _get(sess, championship_id)
    if c.archived_at:
        raise HTTPException(409, "league archived: it no longer takes changes")
    return c


@router.post("", response_model=Championship, status_code=201)
def create(body: ChampionshipIn, sess: SessionDep) -> Championship:
    c = Championship(**{**body.model_dump(), "penalties": [p.model_dump() for p in body.penalties], "car_setups": body.car_setups or {}})
    missing = sorted({n for n in c.car_setups.values() if not (content.setups_dir() / f"{n}.ini").is_file()})
    if missing:
        raise HTTPException(400, f"setups not uploaded: {', '.join(missing)}")
    sess.add(c)
    sess.commit()
    sess.refresh(c)
    return c


@router.get("", response_model=list[Championship])
def list_championships(sess: SessionDep) -> list[Championship]:
    return list(sess.exec(select(Championship)).all())


@router.get("/rulebook/presets")
def rulebook_presets() -> dict[str, Rulebook]:
    """Templates to copy into a league (they are not kept in sync with it)."""
    return PRESETS


@router.get("/{championship_id}", response_model=Championship)
def get(championship_id: int, sess: SessionDep) -> Championship:
    return _get(sess, championship_id)


def _refuse_racing_rule_edit(sess: SessionDep, championship_id: int) -> None:
    # ponytail: check-then-write, not atomic with a race starting in the same instant; and a session applied before snapshots existed whose schedule is already "done" is not seen. Lock per server if that ever bites.
    from app import supervisor
    servers = {server.id for server in sess.exec(select(Server))
               if (server.session or {}).get("rulebook_league_id") == championship_id}
    for schedule in sess.exec(select(Schedule).where(Schedule.state.in_(("running", "hot")))):
        event = sess.get(Event, schedule.event_id)
        if event and event.league_id == championship_id:
            servers.add(schedule.server_id)
    for server_id in servers:
        inst = supervisor.get(server_id)
        if (inst and inst.running and inst.acsp
                and (inst.acsp.session or {}).get("session_type") == 3):
            raise HTTPException(409, "race in progress: rulebook is frozen; retry for the next session")


@router.patch("/{championship_id}", response_model=Championship)
@serialized
def update(championship_id: int, body: ChampionshipIn, sess: SessionDep) -> Championship:
    c = get_open(sess, championship_id)
    sent = body.model_dump(exclude_unset=True)
    if {"points_system", "penalties", "auto_rules"} & sent.keys():
        _refuse_racing_rule_edit(sess, championship_id)
    if c.rulebook and {"points_system", "penalties", "auto_rules"} & sent.keys():
        raise HTTPException(409, "this league has a rulebook: its points, catalogue and detectors are edited there (PUT /championships/{id}/rulebook)")
    missing = sorted({n for n in (sent.get("car_setups") or {}).values() if not (content.setups_dir() / f"{n}.ini").is_file()})
    if missing:
        raise HTTPException(400, f"setups not uploaded: {', '.join(missing)}")
    if "car_setups" in sent and sent["car_setups"] is None:
        sent["car_setups"] = {}
    for k, v in sent.items():   # only what was sent: an older client that sends name + points leaves the league rules alone
        setattr(c, k, [p.model_dump() for p in body.penalties] if k == "penalties" else v)
    sess.add(c)
    sess.commit()
    sess.refresh(c)
    return c


@router.get("/{championship_id}/requirements")
def get_requirements(championship_id: int, sess: SessionDep) -> dict:
    """What players must install for this league: its own list when it has one (`own`), else the global one."""
    c = _get(sess, championship_id)
    return {"own": c.requirements is not None, **requirements.current(c.id)}


@router.put("/{championship_id}/requirements")
@serialized
def put_requirements(championship_id: int, body: requirements.RequirementsIn, sess: SessionDep) -> dict:
    c = get_open(sess, championship_id)
    c.requirements = body.model_dump()
    sess.add(c)
    sess.commit()
    return {"own": True, **requirements.current(c.id)}


@router.delete("/{championship_id}/requirements")
@serialized
def reset_requirements(championship_id: int, sess: SessionDep) -> dict:
    """Back to the global list."""
    c = get_open(sess, championship_id)
    c.requirements = None
    sess.add(c)
    sess.commit()
    return {"own": False, **requirements.current(c.id)}


@router.delete("/{championship_id}", status_code=204)
@serialized
def delete(championship_id: int, sess: SessionDep) -> None:
    c = get_open(sess, championship_id)
    events = sess.exec(
        select(ChampionshipEvent).where(ChampionshipEvent.championship_id == championship_id)
    )
    for e in events:
        sess.delete(e)
    for m in sess.exec(select(LeagueMember).where(LeagueMember.championship_id == championship_id)):
        sess.delete(m)
    for x in sess.exec(select(LeagueSuspension).where(LeagueSuspension.championship_id == championship_id)):
        sess.delete(x)
    sess.flush()  # children out before the FK-checked parent delete
    sess.delete(c)
    sess.commit()


class EventIn(BaseModel):
    server_id: int
    filename: str
    scores: bool = True   # False: listed in the results, no points (a practice)


class EventPatch(BaseModel):
    scores: bool


@router.post("/{championship_id}/events", response_model=ChampionshipEvent, status_code=201)
@serialized
def add_event(championship_id: int, body: EventIn, sess: SessionDep) -> ChampionshipEvent:
    league = get_open(sess, championship_id)
    if not result_path(body.server_id, body.filename).is_file():
        raise HTTPException(404, "result not found")
    made = result_path(body.server_id, body.filename).stat().st_mtime
    ran = sess.exec(select(Schedule).where(Schedule.server_id == body.server_id, Schedule.start_at <= made, Schedule.start_at >= made - 12 * 3600).order_by(Schedule.start_at.desc())).first()   # the event that ran it (its title names the race); None = not from a schedule
    event = sess.get(Event, ran.event_id) if ran else None
    from app.league import counted_rules   # (here, not on top: app.league imports this module's neighbours)
    e = ChampionshipEvent(
        championship_id=championship_id, server_id=body.server_id, filename=body.filename, scores=body.scores, event_id=ran.event_id if ran else None,
        rulebook_snapshot=(counted_rules(sess, body.server_id, league, event, ran) if event else _event_rules(league, event)).model_dump(mode="json")   # (frozen at the start of the session when the server still holds it)
    )
    sess.add(e)
    sess.commit()
    sess.refresh(e)
    return e


@router.patch("/{championship_id}/events/{event_id}", response_model=ChampionshipEvent)
@serialized
def patch_event(championship_id: int, event_id: int, body: EventPatch, sess: SessionDep) -> ChampionshipEvent:
    """Whether a counted result adds to the table (the points are computed live from the files: the table follows at once). Suspensions already served by it stay served."""
    get_open(sess, championship_id)
    e = sess.get(ChampionshipEvent, event_id)
    if not e or e.championship_id != championship_id:
        raise HTTPException(404, "event not found")
    e.scores = body.scores
    sess.add(e)
    sess.commit()
    sess.refresh(e)
    return e


@router.delete("/{championship_id}/events/{event_id}", status_code=204)
@serialized
def remove_event(championship_id: int, event_id: int, sess: SessionDep) -> None:
    get_open(sess, championship_id)
    e = sess.get(ChampionshipEvent, event_id)
    if not e or e.championship_id != championship_id:
        raise HTTPException(404, "event not found")
    sess.delete(e)
    sess.commit()


@router.get("/{championship_id}/events", response_model=list[ChampionshipEvent])
def list_events(championship_id: int, sess: SessionDep) -> list[ChampionshipEvent]:
    c = _get(sess, championship_id)
    if c.archived_at:   # the result files are gone: the counted races are listed from the archive (negative ids: they are not rows any more)
        arch = sess.get(ChampionshipArchive, championship_id)
        return [ChampionshipEvent(id=-(i + 1), championship_id=championship_id, server_id=r["server_id"], filename=r["filename"], session_type=r["session_type"],
                                  created_at=c.archived_at, scores=r.get("scores", True)) for i, r in enumerate(arch.data.get("races", []) if arch else [])]
    return list(
        sess.exec(select(ChampionshipEvent).where(ChampionshipEvent.championship_id == championship_id))
    )


def _stage_places(parsed: dict, nonrun: frozenset) -> dict[str, list[tuple[int, int]]]:
    """{steam id: [(stage, place)]} from the order recorded at the end of each stage: only the cars of this result count, and the ones that do not race take no place."""
    in_result = {e["driver_guid"] for e in parsed["classification"] if e["driver_guid"]} - nonrun
    out: dict[str, list[tuple[int, int]]] = {}
    for st in parsed.get("stages", []):
        place = 0
        for guid in st["order"]:
            if guid in in_result:
                place += 1
                out.setdefault(guid, []).append((st["stage"], place))
    return out


def _source(p) -> str:
    """Where a penalty came from. A confirmed cuts warning (app/stewards/auto.py `cut_notices`) has no auto_key: its reason says it.
    ponytail: a hand-written one whose reason starts the same also reads as cuts (it is about the same cuts); store the origin on Penalty if that ever differs."""
    if p.auto_key:
        return p.auto_key.split(":")[0]
    return "cuts" if p.reason.startswith("Cortes de pista") else "steward"


def score(sess, c: Championship) -> tuple[list[dict], list[dict]]:
    """(standings, races) of a running league, computed from its result files and the stewards' penalties. `standings` is the ranked table; `races` is, for every
    counted result in the order they were added, a summary the archive keeps (app/archive.py): the classification after penalties with the points each driver
    got, and the penalties with their reason. No laps and no cuts."""
    events = sess.exec(
        select(ChampionshipEvent).where(ChampionshipEvent.championship_id == c.id).order_by(ChampionshipEvent.id)
    ).all()

    table, stage_table, min_pct = effective(c).scoring.table, effective(c).scoring.stage_points, effective(c).scoring.min_laps_pct
    titles = {ev.id: ev.title for ev in sess.exec(select(Event).where(Event.id.in_({e.event_id for e in events if e.event_id}))).all()}   # acServer writes no Name: the race is called what the event that ran it was
    totals: dict[str, dict] = {}
    races: list[dict] = []
    for e in events:
        p = result_path(e.server_id, e.filename)
        if not p.is_file():
            continue
        nonrun = non_racing_for(sess, e.server_id, e.filename)
        pens = penalties_for(sess, e.server_id, e.filename)
        raw = parse_result_file(p, lambda: join_guids_for(sess, p))
        raw["classification"] = [entry for entry in raw["classification"] if entry["driver_guid"] not in nonrun]
        parsed = apply_penalties(raw, pens, nonrun)
        scoring = parsed["type"] == "Race" and e.scores   # a practice counted without points is only listed. ponytail: only Race sessions score; add a per-event flag if a league wants qualy points
        rows = []
        cut_laps: dict[str, int] | None = None   # laps with at least one track cut, per driver; None = this result does not say (not the same as 0)
        if any(lap.get("cuts") is not None for lap in parsed["laps"]):
            cut_laps = Counter(lap["driver_guid"] for lap in parsed["laps"] if lap.get("cuts") and (lap.get("lap_time_ms") or 0) > 0)
        stage_places = _stage_places(parsed, nonrun) if scoring and stage_table else {}   # {steam id: [(stage, place)]}: the first of the order at the end of each stage but the last
        staged: set[str] = set()
        laps_known = any(x["laps"] for x in parsed["classification"])   # (a result with no lap data cannot say who drove: no lap rule then)
        need = -(-max((x["laps"] for x in parsed["classification"] if not x["disqualified"]), default=0) * min_pct // 100)   # laps for the minimum: the % of the winner's, rounded up
        for entry in parsed["classification"]:
            guid = entry["driver_guid"]
            pos = entry["position"]  # after penalties; None = disqualified, scores nothing
            dns = bool(scoring and laps_known and not entry["laps"])   # in the result but drove no lap: not in the race, scores nothing and does not count as a race
            dnf = bool(scoring and laps_known and entry["laps"] and entry["laps"] < need)   # drove, but less than the league's minimum: classified, no points
            counts = scoring and guid and guid not in nonrun and not dns   # the safety car, the race director and the caster do not score
            points = table[pos - 1] if counts and not dnf and pos and pos <= len(table) else 0
            stages = stage_places.get(guid, []) if counts and not dnf and guid not in staged else []   # (a DNF below the league's minimum scores nothing, stage points included)   # (a driver listed twice gets their stages once)
            staged.add(guid)   # (a stage point is kept by whoever earned it, also if they are disqualified afterwards, as in NASCAR)
            stage_points = sum(stage_table[place - 1] for _, place in stages if place <= len(stage_table))
            rows.append({"stages": [{"stage": s, "place": p} for s, p in stages], "stage_points": stage_points, "total_points": points + stage_points - (entry["points_penalty"] if counts else 0),
                         "status": "DSQ" if entry["disqualified"] else "DNS" if dns else "DNF" if dnf else "", "position": pos, "original_position": entry["original_position"], "driver_guid": guid, "driver_name": entry["driver_name"], "car_model": entry["car_model"],
                         "best_lap_ms": entry["best_lap_ms"], "total_time_ms": entry["total_time_ms"], "adjusted_total_ms": entry["adjusted_total_ms"], "gap_ms": entry["gap_ms"],
                         "laps": entry["laps"], "disqualified": entry["disqualified"], "cut_laps": None if cut_laps is None else cut_laps[guid], "points": points, "points_penalty": entry["points_penalty"] if counts else 0})
            if not counts:
                continue
            row = totals.setdefault(
                guid, {"driver_guid": guid, "driver_name": entry["driver_name"], "points": 0, "wins": 0, "podiums": 0, "races": 0, "penalty_points": 0, "stage_points": 0, "stage_wins": 0}
            )
            row["driver_name"] = entry["driver_name"]
            row["points"] += points + stage_points - entry["points_penalty"]
            row["stage_points"] += stage_points
            row["stage_wins"] += sum(1 for _, place in stages if place == 1)
            row["penalty_points"] += entry["points_penalty"]
            row["wins"] += pos == 1 and not dnf
            row["podiums"] += bool(pos and pos <= 3 and not dnf)
            row["races"] += 1
        races.append({"id": e.id, "scores": e.scores, "filename": e.filename, "server_id": e.server_id, "session_type": e.session_type or parsed["type"], "type": parsed["type"], "name": parsed["name"] or titles.get(e.event_id),
                      "track": parsed["track"], "track_config": parsed["track_config"], "classification": rows,
                      "closed": aged_out(e.filename) or sess.get(ResultClose, (e.server_id, e.filename)) is not None,
                      "penalties": [{"driver_guid": x.driver_guid, "kind": x.kind, "value": x.value, "reason": x.reason, "created_by": x.created_by,
                                     "source": _source(x)} for x in pens]})

    ranked = sorted(totals.values(), key=lambda r: (-r["points"], -r["wins"]))
    for i, row in enumerate(ranked):
        row["position"] = i + 1
    return ranked, races


@router.get("/{championship_id}/races")
def races(championship_id: int, sess: SessionDep) -> list[dict]:
    """Every counted result with its classification after the stewards' penalties (position, original_position, adjusted time, points) and the penalties
    with their reason: what the public site shows. An archived league answers from its snapshot. Who penalised is not given out."""
    c = _get(sess, championship_id)
    arch = sess.get(ChampionshipArchive, championship_id) if c.archived_at else None
    out = (arch.data.get("races", []) if arch else []) if c.archived_at else score(sess, c)[1]
    return [{**r, "closed": bool(arch) or r.get("closed", False),   # (an archived league takes no more penalties: its results are final)
             "penalties": [{k: v for k, v in p.items() if k != "created_by"} for p in r.get("penalties", [])]} for r in out]


@router.get("/{championship_id}/standings")
def standings(championship_id: int, sess: SessionDep) -> list[dict]:
    c = _get(sess, championship_id)
    if c.archived_at:   # history: the table as it was when the league ended
        arch = sess.get(ChampionshipArchive, championship_id)
        return arch.data.get("standings", []) if arch else []
    return score(sess, c)[0]


# --- the rulebook (app/rulebook.py) ---

@router.get("/{championship_id}/rulebook")
def get_rulebook(championship_id: int, sess: SessionDep) -> dict:
    c = _get(sess, championship_id)
    from app.league import rulebook_overrides
    rb = effective(c)
    return {"source": "rulebook" if c.rulebook else "legacy", "rulebook": rb, "overrides_server": rulebook_overrides(rb) if c.rulebook else []}   # (the sections that decide over the server's while an event of this league runs)


@router.put("/{championship_id}/rulebook", response_model=Rulebook)
@serialized
def put_rulebook(championship_id: int, body: Rulebook, sess: SessionDep) -> Rulebook:
    c = get_open(sess, championship_id)
    _refuse_racing_rule_edit(sess, championship_id)
    c.rulebook = body.model_dump()
    sess.add(c)
    sess.commit()
    return body


class DryRunIn(BaseModel):
    server_id: int
    filename: str
    rulebook: Rulebook | None = None   # try one that is not saved; omitted = the league's own


# What the rules say that no result file can show: said out loud so nobody reads "no warnings" as "no infractions".
NOT_EVALUATED = ["contactos y de quién es la culpa", "ventaja obtenida en un exceso de límites", "devolver tiempo o posición", "velocidad y línea de boxes", "banderas"]


@router.post("/{championship_id}/rulebook/dry-run")
def dry_run(championship_id: int, body: DryRunIn, sess: SessionDep) -> dict:
    """Calibration: what a rulebook WOULD warn about in a result that already exists. Reads the result and the league; writes nothing."""
    c = _get(sess, championship_id)
    path = result_path(body.server_id, body.filename)
    if not path.is_file():
        raise HTTPException(404, "result not found")
    rb = body.rulebook or effective(c)
    parsed = parse_result_file(path, lambda: join_guids_for(sess, path))
    racing = {e["driver_guid"] for e in parsed["classification"]} - non_racing_for(sess, body.server_id, body.filename)
    cut = rb.detectors.cuts
    if cut:
        cut = cut.model_copy(update={"max_seconds": min(cut.max_seconds, rb.neutralization.max_auto_time_penalty_s)})
    drafts = [] if not cut else ladder_drafts(parsed, cut, racing, rb.neutralization.max_auto_time_penalty_s) if cut.ladder else cut_drafts(parsed, cut, racing)
    return {"type": parsed["type"], "cuts_rule": cut, "notices": drafts, "not_evaluated": NOT_EVALUATED}
