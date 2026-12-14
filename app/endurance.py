"""Endurance: cars shared by several drivers (a driver swap) and what the board records of them.

A slot of the entry list whose GUID holds several Steam IDs («a;b», which acServer itself offers to any of them: `Driver.GuidsList`) is ONE car for all its drivers: the live board keeps
its laps and its place whoever sits in it, and writes down each driver's stint (`Driver.stints`: who, from when to when). The board knows the shared slots from `LiveBoard.shared`."""
from __future__ import annotations

import json
import logging

log = logging.getLogger(__name__)


def slot_guids(entry_list: list[dict] | None) -> dict[int, tuple[str, ...]]:
    """{car id: the Steam IDs that may sit in it} of the SHARED cars (the slots whose GUID holds a ';'): the ones a driver's own script may claim (`HLHWHO`)."""
    return {i: tuple(g for g in str(e.get("GUID") or "").split(";") if g) for i, e in enumerate(entry_list or ()) if ";" in str(e.get("GUID") or "")}


def shared_slots(entry_list: list[dict] | None) -> frozenset[int]:
    """The car ids (indexes of the CAR_n sections) shared by several drivers: their GUID holds a ';'."""
    return frozenset(slot_guids(entry_list))


def slot_teams(entry_list: list[dict] | None) -> dict[int, str]:
    """{shared car id: its team} of the ones that have one: what the car is called, plus the initials of whoever drives (`HLHNAME`)."""
    return {i: t for i in slot_guids(entry_list) if (t := str(entry_list[i].get("TEAM") or "").strip())}


def rules_of(session: dict | None) -> dict | None:
    """The rules as the live client reads them: `Server.session["endurance"]` plus the slots of the casters (shared among them, but nobody swaps there)."""
    session = active(session)
    rules = session.get("endurance")
    return {**rules, "spectator_cars": [i for i, e in enumerate(session.get("entries") or ()) if e.get("spectator")]} if rules else rules


def hub_view(session: dict | None, shared: frozenset[int]) -> dict:
    """What the drivers' scripts need: the shared cars (they say who is driving and what the car has left) and, in an endurance with spectator slots, the cars that do not move."""
    session = active(session)
    watch = [i for i, e in enumerate(session.get("entries") or ()) if e.get("spectator")] if session.get("spectator_slots") else []
    return {k: v for k, v in (("shared", sorted(shared)), ("spectators", watch)) if v}   # (nothing on a server without them: its race state is what it was)


def load(server_id: int) -> tuple[dict[int, tuple[str, ...]], dict | None, dict[int, str]]:
    """({shared car: its Steam IDs}, the endurance rules, {shared car: its team}) of the server's saved set-up: read when its ACSP client is made; an apply refreshes both."""
    from sqlmodel import Session

    from app.db import engine
    from app.models import Server
    with Session(engine) as s:
        srv = s.get(Server, server_id)
        return (slot_guids(srv.entry_list), rules_of(srv.session), slot_teams(srv.entry_list)) if srv else ({}, None, {})


def active(session: dict | None) -> dict:
    """The saved session as the endurance module reads it: nothing while the panel's switch is off."""
    s = session or {}
    return {} if s.get("endurance_off") else s


def initials(name: str) -> str:
    """Two letters of a driver for the name of a shared car: first name + first surname («Juan Arturo Pérez Rodríguez» -> JP, with three or more words the surname is the
    one before last), and the first two letters of a single word («Pablo» -> PA). Particles (de, la, del…) are not names."""
    words = [w for w in (name or "").split() if w[0].isalnum() and w.lower() not in ("de", "del", "la", "las", "los", "y", "da", "dos", "van", "von")]
    if len(words) < 2:
        return (words[0] if words else "")[:2].upper()
    return (words[0][0] + words[-2 if len(words) > 2 else 1][0]).upper()


def share_cars(entries: list, team_cars: bool, spectator_slots: int) -> list:
    """The entry list of an endurance event from one entry per roster driver (`league.session_for`).

    `team_cars`: the drivers of the same TEAM and car model are ONE car: its slot's GUID holds all their Steam IDs («a;b;c») and acServer offers the car to any of them.
    The team's name is what tells the cars apart, so two cars of a team are two team names («Rojo #1», «Rojo #2»). A driver with no team keeps a car of his own.
    `spectator_slots` > 0: the spectators (casters, director) do not take a slot each: that many slots, each with the SAME list of their Steam IDs, so a spectator takes
    whichever is free and nobody outside the list can (they stay in the pits like any caster)."""
    if not team_cars and not spectator_slots:
        return entries   # (nothing asked: the list as it was)
    racers = [e for e in entries if not e.spectator]
    spectators = [e for e in entries if e.spectator]
    out: list = []
    if team_cars:
        by_car: dict[tuple[str, str], int] = {}
        for e in racers:
            key = (e.team.strip().lower(), e.model)
            if not key[0]:
                out.append(e)
            elif key in by_car:
                mine = out[by_car[key]]
                out[by_car[key]] = mine.model_copy(update={"guid": ";".join(dict.fromkeys(filter(None, f"{mine.guid};{e.guid}".split(";"))))})
            else:
                by_car[key] = len(out)
                out.append(e)
    else:
        out = racers
    if spectator_slots and spectators:
        pool = ";".join(dict.fromkeys(g for e in spectators for g in e.guid.split(";") if g))
        out += [spectators[0].model_copy(update={"guid": pool, "driver_name": "Spectator"}) for _ in range(min(spectator_slots, len(spectators)))]
    else:
        out += spectators
    return out


# --- stints: who drove how long, what the rules say about it, and the reminder to pit ---

GRACE_PIT_S = 60.0   # after the lap of grace: the time to get from the line to the box when the pit lane crosses it

def _runs(stints: list[dict], now: float) -> list[dict]:
    """The stints of one car with the consecutive ones of the SAME driver joined (a driver who reconnects after a crash did not change: his run goes on).
    [{guid, name, start, seconds, open, verified, laps}] (`laps`: the seconds of the run at each crossing of the line); `seconds` counts the time connected (the car is his), `start` = when the run began, `open` = he is in the car now.
    Read from a request thread while the ACSP thread writes: a copy of the list and ONE read of each `end`."""
    runs: list[dict] = []
    for st in list(stints):
        end = st["end"]
        sec = max(0.0, (end if end is not None else now) - st["start"])
        before = runs[-1]["seconds"] if runs and runs[-1]["guid"] == st["guid"] else 0.0
        crossed = [before + max(0.0, t - st["start"]) for t in list(st.get("laps", ()))]
        if runs and runs[-1]["guid"] == st["guid"]:
            runs[-1]["laps"] += crossed
            runs[-1]["seconds"] += sec
            runs[-1]["open"] = end is None
            runs[-1]["verified"] = runs[-1]["verified"] and st.get("verified", True)
        else:
            runs.append({"guid": st["guid"], "name": st["name"], "start": st["start"], "seconds": sec, "open": end is None, "verified": st.get("verified", True), "laps": crossed})
    return runs


def _overstayed(run: dict, max_s: float) -> bool:
    """A stint past its limit, with the lap of grace used up: the lap in progress at the limit and ONE whole lap more to come in."""
    late = [t for t in run["laps"] if t > max_s]
    return len(late) >= 2 and run["seconds"] > late[1] + GRACE_PIT_S


def _team_cars(board, rules: dict | None) -> frozenset:
    """The cars the time-at-the-wheel rules are of: the shared cars minus the spectator slots (casters share one GUID list like a team does, but they drive nothing: longpit.py skips them too)."""
    return board.shared - frozenset((rules or {}).get("spectator_cars", ()))


def report(board, rules: dict | None, now: float, final: bool = False, slots: dict[int, list[str]] | None = None) -> list[dict]:
    """One entry per car: its runs, the time each driver has driven and the rules' breaches. `final` (the race is over): a driver who drove less than `min_drive_min` is a breach too, and so is a car with fewer than `min_swaps` driver swaps.
    `slots` = {car_id: [the Steam IDs of the car's drivers]} (the entry list's shared cars): a driver who never sat in the car has driven 0, so he is short too.
    A suggestion for the stewards, never a verdict: nothing here is applied by itself."""
    max_s, min_s = (rules or {}).get("max_stint_min", 0) * 60, (rules or {}).get("min_drive_min", 0) * 60
    swaps = (rules or {}).get("min_swaps", 0) if final else 0
    team = _team_cars(board, rules)
    spectators = (rules or {}).get("spectator_cars", ())
    slots = {c: g for c, g in (slots or {}).items() if c not in spectators}   # (a spectator slot is never «a shared car nobody sat in»)
    out = []
    for d in list(board.drivers):
        runs = _runs(d.stints, now)
        drive: dict[str, float] = {}
        names: dict[str, str] = {}
        for r in runs:
            drive[r["guid"]] = drive.get(r["guid"], 0.0) + r["seconds"]
            names[r["guid"]] = r["name"]
        breaches = []
        if d.car_id not in team:
            pass   # (the rules are of a car with several drivers: a driver of their own car, or the pace car, hands it to nobody)
        elif max_s:
            breaches += [{"kind": "max_stint", "guid": r["guid"], "name": r["name"], "seconds": round(r["seconds"]), "limit_s": max_s} for r in runs if _overstayed(r, max_s)]
        if min_s and final and d.car_id in team:
            for g in dict.fromkeys([*drive, *(slots or {}).get(d.car_id, ())]):
                if drive.get(g, 0.0) < min_s:
                    breaches.append({"kind": "min_drive", "guid": g, "name": names.get(g, ""), "seconds": round(drive.get(g, 0.0)), "limit_s": min_s})
        if d.car_id in team and max(0, len(runs) - 1) < swaps:   # (a run is one driver's turn: coming back after a crash is not a swap)
            breaches.append({"kind": "min_swaps", "swaps": max(0, len(runs) - 1), "limit": swaps})
        out.append({"car_id": d.car_id, "model": d.model, "laps": d.laps, "connected": d.connected, "current": d.guid if d.connected else "",
                    "runs": [{**{k: v for k, v in r.items() if k != "laps"}, "seconds": round(r["seconds"])} for r in runs], "drive_s": {g: round(v) for g, v in drive.items()}, "breaches": breaches})
    if (min_s and final) or swaps:   # a shared car nobody ever sat in: every one of its drivers is at 0
        seen = {c["car_id"] for c in out}
        out += [{"car_id": i, "model": "", "laps": 0, "connected": False, "current": "", "runs": [], "drive_s": {},
                 "breaches": [{"kind": "min_drive", "guid": g, "name": "", "seconds": 0, "limit_s": min_s} for g in gs if min_s] + ([{"kind": "min_swaps", "swaps": 0, "limit": swaps}] if swaps else [])} for i, gs in (slots or {}).items() if i not in seen]
    return out


def file(server_id: int, filename: str, board, rules: dict | None, results_dir, now: float) -> None:
    """The race ended and acServer wrote `filename`: the final report (who drove how long, the breaches) goes beside it as `<result>.endurance`. The live report lives in the board, which the next session of a
    looping server wipes; nobody had to ask for `?final=true` before that. Races only, and only where there are rules and shared cars."""
    name = str(filename).replace("\\", "/").rsplit("/", 1)[-1]
    if not rules or not board.shared or not name.endswith("_RACE.json"):
        return
    slots = {c: list(g) for c, g in board.slot_guids.items() if len(g) > 1}
    try:
        (results_dir / (name[: -len(".json")] + ".endurance")).write_text(json.dumps({"rules": rules, "cars": report(board, rules, now, True, slots)}))
    except OSError:
        log.exception("could not write the endurance report of %s", name)


SAY = {   # the screen messages (the website translates them: OPR WP/banner_i18n.py; tests/test_notice_texts.py fails when one changes)
    "warn": "PIT en {mins} min: fin de tu relevo",
    "over": "RELEVO AGOTADO: entra a boxes y cede el coche",
    "swaps": "RELEVOS {done} de {need}",
    "swaps_due": "RELEVOS PENDIENTES: {left} · entra a boxes y cede el coche",
}


def remind(board, rules: dict | None, now: float, sent: set) -> list[tuple[int, str]]:
    """The (car_id, text) reminders due: `warn_before_min` before the driver's run reaches `max_stint_min`, and when it does. `sent` (the caller's) makes each one go once per run."""
    if not rules or not rules.get("max_stint_min"):
        return []
    limit, before = rules["max_stint_min"] * 60, rules.get("warn_before_min", 5) * 60
    out, team = [], _team_cars(board, rules)
    for d in list(board.drivers):
        if not d.connected or d.car_id not in team:
            continue
        runs = _runs(d.stints, now)
        if not runs or not runs[-1]["open"]:
            continue
        left = limit - runs[-1]["seconds"]
        mins = max(1, round(left / 60))
        for level, due, text in (("over", left <= 0, SAY["over"]), ("warn", left <= before, SAY["warn"].format(mins=mins))):
            key = (d.car_id, d.guid, runs[-1]["start"], level)   # (the run's start tells one run from another, in this session and in the next)
            if due and key not in sent:
                sent.add(key)
                out.append((d.car_id, text))
                break   # (one reminder per look; «over» comes first when it is already past)
    return out


def swaps_due(board, rules: dict | None, now: float, sent: set) -> list[tuple[int, str]]:
    """The (car_id, text) notices of `min_swaps` in a race: «n of m» when a driver known to be at the wheel takes a shared car, and «swaps pending» in the last part of the race (the last 20 % of
    its laps; of a timed one 20 %, never more than 20 min) for a car still short. Each once per run."""
    need, s = (rules or {}).get("min_swaps", 0), board.session or {}
    if not need or s.get("session_type") != 3:
        return []
    laps, total = s.get("laps") or 0, (s.get("time_min") or 0) * 60
    if laps:
        late = max((d.laps for d in list(board.drivers)), default=0) >= laps * 0.8
    else:
        late = total > 0 and total - board.elapsed_ms(now) / 1000 <= min(1200, total * 0.2)
    out, team = [], _team_cars(board, rules)
    for d in list(board.drivers):
        runs = _runs(d.stints, now)
        if not d.connected or d.car_id not in team or not runs or not runs[-1]["open"]:
            continue
        done, start = len(runs) - 1, runs[-1]["start"]
        known = d.stints[-1].get("verified", True)   # (until then the car shows the first Steam ID of its list: a swap may be missing or made up)
        for key, due, text in (("count", known, SAY["swaps"].format(done=done, need=need)),   # (verified = their script is up: it can draw the banner)
                               ("due", late and done < need and (known or now - d.stints[-1]["start"] >= 60),   # (60 s without a script: it has none, the chat tells them)
                                SAY["swaps_due"].format(left=need - done))):
            if due and (d.car_id, start, key) not in sent:
                sent.add((d.car_id, start, key))
                out.append((d.car_id, text))
    return out


def annotate(lb: dict, drivers: list, shared: frozenset[int], now: float) -> dict:
    """The public side of the stints, for the live page: on each SHARED car, `Drivers` = [{name, seconds}] (everyone who has driven it, in order of first turn) and `StintS` = how long
    the driver now in it has been at the wheel. Only names and times: the rules' breaches are the stewards' (`report`)."""
    by_car = {d.car_id: d for d in list(drivers) if d.car_id in shared}
    for key in ("ConnectedDrivers", "DisconnectedDrivers"):
        for e in lb.get(key, ()):
            d = by_car.get(e["CarInfo"].get("CarID"))
            if not d:
                continue
            runs = _runs(d.stints, now)
            total: dict[str, dict] = {}
            for r in runs:
                t = total.setdefault(r["guid"], {"name": r["name"], "seconds": 0})
                t["seconds"] += round(r["seconds"])
            e["Drivers"] = list(total.values())
            if runs and runs[-1]["open"]:
                e["StintS"] = round(runs[-1]["seconds"])
    return lb


UNVERIFIED_S = 60.0   # s a shared car may have a driver nobody has identified before it is told the hub is missing


def unverified(board, now: float, told: set, rules: dict | None = None) -> list[tuple[int, float]]:
    """[(car_id, run start)] of the shared cars whose driver has been there UNVERIFIED for UNVERIFIED_S (his script never said HLHWHO: no CSP hub). Once per run (`told` is the caller's)."""
    out, team = [], _team_cars(board, rules)
    for d in list(board.drivers):
        if d.connected and d.car_id in team and not d.verified and d.stints and d.stints[-1]["end"] is None:
            start = d.stints[-1]["start"]
            if now - start >= UNVERIFIED_S and (d.car_id, start) not in told:
                told.add((d.car_id, start))
                out.append((d.car_id, start))
    return out
