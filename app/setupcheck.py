"""Fixed-setup check: what each driver's game says its setup is, against the fixed setup acServer was told to lock that car to.

The CSP trainer of every driver (OPR WP static/csp/opr_trainer.lua) reads `ac.getSetupSpinners()` (every section of the car's setup.ini with its integer VALUE), whether the setup menu is
editable and CSP's own verdict, and posts it with its telemetry token; the website turns the token into the Steam ID, finds the server and slot (/telemetry-feed) and posts it to
POST /servers/{id}/race-control/setup-report (app/racecontrol.py), which checks the slot is still that Steam ID's. Here: the FIXED_SETUP of that CAR_n in the entry_list.ini the server is
running (data_dir/instances/<id>/cfg/entry_list.ini, written at start), its file in content.setups_dir(), the comparison, and the last result of each slot (memory, this process).
GET /servers/{id}/race-control/setup-reports lists the connected cars with their status for /admin/setup.

AUTHENTICATED, SELF-DECLARED: the token says WHO sent it, not that the values are true (the driver controls their own game). A difference is evidence for a human, never a verdict here:
nothing is kicked by this module. Units: the spinner value is assumed to be the setup.ini VALUE (same integer); unverified in a real client when this was written.
"""
import configparser
import re
import threading
import time
from pathlib import Path

from app import content
from app.config import settings

LIVE_S = 60   # s a report counts (the trainer sends one every 30 s at least, and at once when something changes)
IGNORED = {"CAR", "__EXT_PATCH"}   # sections of a setup file that are not setup items
# ponytail: a first guess at what a driver may change from the cockpit (brake bias, engine/ERS maps, fuel from the pit menu): shown, never an alert. Tune it with the first real reports.
COCKPIT = re.compile(r"(FRONT_BIAS|BRAKE_POWER_MULT|ENGINE_LIMITER|FUEL|TURBO_\d+|ENGINE_BRAKE.*|MGU[HK]_.*|ERS_.*)")
# ponytail: the setup items of each group of the panel's checkboxes, by the usual names of AC's setup.ini; a name in no group stays locked. Add names as real cars show them.
TEAM_GROUPS = {"wings": r"WING_\d+", "pressures": r"PRESSURE_[A-Z]{2}", "tyres": r"TYRES|COMPOUND", "brakes": r"BRAKE_POWER_MULT|FRONT_BIAS", "diff": r"DIFF_.+",
               "dampers": r"DAMP_.+", "springs": r"SPRING_RATE_.+|ROD_LENGTH_.+|PACKER_RANGE_.+|BUMP_?STOP.*", "geometry": r"CAMBER_.+|TOE_.+", "arbs": r"ARB_.+",
               "gears": r"(INTERNAL_)?GEAR_.+|GEARSET|FINAL.*"}
TEAM_DEFAULT = ("wings", "pressures", "tyres")
SETUP_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\- ]{0,84}\.ini")   # FIXED_SETUP as the manager writes it (a name, never a path)

_lock = threading.Lock()
_reports: dict[tuple[int, int, str], dict] = {}   # (server id, car slot, Steam ID) -> the last result of that driver in that slot: a late report of a previous driver lands on its own key, never on the new one's
_cache: dict[str, tuple[float, dict | None]] = {}   # file path -> (mtime, values or None): the fixed setups and entry lists, read again only when they change


def _parser() -> configparser.ConfigParser:
    p = configparser.ConfigParser(strict=False, interpolation=None)   # (AC files repeat keys and carry '%' in values; names keep their case)
    p.optionxform = str
    return p


def setup_values(text: str) -> dict[str, int] | None:
    """{SECTION: VALUE} of a setup file: only sections with an integer VALUE (not [CAR] or [__EXT_PATCH]). None when the file cannot be read as an INI."""
    p = _parser()
    try:
        p.read_string(text)
    except configparser.Error:
        return None
    out = {}
    for sec in p.sections():
        v = (p[sec].get("VALUE") or "").strip()
        if sec.upper() not in IGNORED and re.fullmatch(r"-?\d{1,9}", v):
            out[sec] = int(v)
    return out


def _cached(path: Path, read) -> dict | None:
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    hit = _cache.get(str(path))
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        value = read(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        value = None
    _cache[str(path)] = (mtime, value)
    return value


def _entry_rows(text: str) -> dict | None:
    """{car slot: {FIXED_SETUP, BALLAST, RESTRICTOR}} of an entry_list.ini (the keys it has, stripped)."""
    p = _parser()
    try:
        p.read_string(text)
    except configparser.Error:
        return None
    out = {}
    for sec in p.sections():
        if m := re.fullmatch(r"CAR_(\d{1,3})", sec):
            out[int(m.group(1))] = {k: (p[sec].get(k) or "").strip() for k in ("FIXED_SETUP", "BALLAST", "RESTRICTOR") if p[sec].get(k) is not None}
    return out


def _server_rules(text: str) -> dict | None:
    """{ABS_ALLOWED, TC_ALLOWED} of a server_cfg.ini [SERVER] (0 off, 1 factory, 2 forced on), the ones it has as integers."""
    p = _parser()
    try:
        p.read_string(text)
    except configparser.Error:
        return None
    sec = p["SERVER"] if p.has_section("SERVER") else {}
    return {k: int(v) for k in ("ABS_ALLOWED", "TC_ALLOWED") if re.fullmatch(r"\d", v := (sec.get(k) or "").strip())}


def _instance_cfg(server_id: int, name: str) -> Path:
    return Path(settings.data_dir) / "instances" / str(server_id) / "cfg" / name


def fixed_for(server_id: int, car_id: int) -> tuple[str | None, dict | None, str | None]:
    """(setup name, its values, error) of the slot: (None, None, None) when the slot has no fixed setup. Reads disk: call it outside any lock."""
    entries = _cached(_instance_cfg(server_id, "entry_list.ini"), _entry_rows)
    if entries is None:
        return None, None, "entry_list.ini unreadable"
    name = (entries.get(car_id) or {}).get("FIXED_SETUP")
    if not name:
        return None, None, None
    if not SETUP_FILE.fullmatch(name):
        return name, None, "odd FIXED_SETUP name"
    values = _cached(content.setups_dir() / name, setup_values)
    if not values:
        return name, None, "setup file missing or unreadable"
    return name, values, None


_team: dict[tuple[int, int], tuple[str, dict]] = {}   # (server, shared car) -> (its first driver of the session, the locked part of that driver's setup)


def team_reference(server_id: int, car_id: int, guid: str, spinners: dict, free: list[str] | None = None) -> dict | None:
    """Endurance: on a SHARED car the first driver sets the car up and the others drive it as it is, but for the groups in `free` (the panel's choice; None = TEAM_DEFAULT)
    and the cockpit items. None for that first driver (the reference follows what they report); for another, the values to compare against. Memory of this process:
    a restarted manager takes the next report as the reference."""
    with _lock:
        first = _team.get((server_id, car_id))
        if first is None or first[0] == guid:
            _team[(server_id, car_id)] = (guid, dict(spinners))
            return None
    allowed = [re.compile(TEAM_GROUPS[g]) for g in (TEAM_DEFAULT if free is None else free) if g in TEAM_GROUPS]
    return {k: v for k, v in first[1].items() if not COCKPIT.fullmatch(k) and not any(r.fullmatch(k) for r in allowed)}   # (filtered now: a change of the panel applies at once)


def forget_team(server_id: int) -> None:
    """A new session: the cars are set up again."""
    with _lock:
        for k in [k for k in _team if k[0] == server_id]:
            del _team[k]


def compare(fixed: dict | None, reported: dict, editable: bool | None, error: str | None) -> dict:
    """The verdict of one report: status free | config_error | diff | editable | incomplete | ok, the differences of locked items, the cockpit ones (information) and what the fixed file has that the game did not report."""
    if fixed is None and error is None:
        return {"status": "free", "diffs": [], "cockpit": [], "missing": [], "compared": 0}
    if error:
        return {"status": "config_error", "error": error, "diffs": [], "cockpit": [], "missing": [], "compared": 0}
    both = sorted(set(fixed) & set(reported))
    diffs = [{"key": k, "fixed": fixed[k], "reported": reported[k]} for k in both if fixed[k] != reported[k] and not COCKPIT.fullmatch(k)]
    cockpit = [{"key": k, "fixed": fixed[k], "reported": reported[k]} for k in both if fixed[k] != reported[k] and COCKPIT.fullmatch(k)]
    missing = sorted(set(fixed) - set(reported))
    if not both:
        status, error = "config_error", "no section of the fixed setup was reported (another car's setup?)"
    elif diffs:
        status = "diff"
    elif editable:
        status = "editable"   # (the menu should be locked with a fixed setup)
    elif missing:
        status = "incomplete"   # (items of the fixed setup the game did not report: nothing proves them equal)
    else:
        status = "ok"
    out = {"status": status, "diffs": diffs, "cockpit": cockpit, "missing": missing, "compared": len(both)}
    if error:
        out["error"] = error
    return out


def declared(server_id: int, car_id: int, d: dict | None) -> list[dict]:
    """Shadow mode (phase 2): what the driver's own game says about itself (the trainer's `shadow` object) against what the server allows that slot. [{key, level, reported, allowed}]:
    level `odd` = the game itself says it breaks a rule of this server (AI driving the car; ABS / TC on where server_cfg.ini says 0); `info` = to look at, units unverified in a real client
    (ballast / restrictor against the slot's entry). Self-declared: a client that cheats can also send the right values; one that sends the wrong ones is worth a look. Reads disk: no lock held."""
    if not d:
        return []
    out = []
    if d.get("ai") is True:
        out.append({"key": "ai", "level": "odd", "reported": True, "allowed": False})
    rules = _cached(_instance_cfg(server_id, "server_cfg.ini"), _server_rules) or {}
    for key, rule in (("abs", "ABS_ALLOWED"), ("tc", "TC_ALLOWED")):
        if isinstance(d.get(key), int) and d[key] > 0 and rules.get(rule) == 0:
            out.append({"key": key, "level": "odd", "reported": d[key], "allowed": 0})
    entry = (_cached(_instance_cfg(server_id, "entry_list.ini"), _entry_rows) or {}).get(car_id) or {}
    for key, ini in (("ballast", "BALLAST"), ("restrictor", "RESTRICTOR")):
        want = entry.get(ini) or "0"
        if isinstance(d.get(key), (int, float)) and re.fullmatch(r"\d{1,5}(\.\d+)?", want) and abs(d[key] - float(want)) > 1:
            out.append({"key": key, "level": "info", "reported": d[key], "allowed": float(want)})
    return out


def publish(server_id: int, car_id: int, guid: str, name: str, fixed_name: str | None, verdict: dict, editable, state, digest, spinners: dict, occupant, shadow: dict | None = None, observed: list | None = None) -> bool:
    """Keep the result unless the slot is no longer that Steam ID's (`occupant()` = who is in it now, read just before writing): a late report of the previous driver never replaces the new one's.
    (The ACSP event loop does not take this lock, so the check is not atomic; it does not need to be: each driver has its own key, and listing() reads the current occupant's.)"""
    with _lock:
        if occupant() != guid:
            return False
        _reports[(server_id, car_id, guid)] = {"guid": guid, "name": name, "fixed": fixed_name, **verdict, "editable": editable, "state": state, "hash": digest, "spinners": dict(spinners),
                                               "declared": dict(shadow or {}), "observed": list(observed or []), "at": time.time()}
    return True


SILENT_S = 20   # s: a car the server saw rolling this recently with no fresh report = our script is silent (missing data: never a verdict)


def listing(server_id: int, cars: dict, gearing: dict | None = None, shadow: dict | None = None) -> list[dict]:
    """Every connected car of the server (`cars` = the ACSP client's {slot: {driver_guid, driver_name}}), with its last live report, or `no_report` when its slot has a fixed setup and nothing fresh came.
    `gearing` = app/live/gearing.py verdicts ({slot: {guid, status, gears, ...}}): each row gets it as `gearing` (its own field: it never replaces the setup's status) and `contradiction` when the
    signed setup says it matches while the wire shows another gearing; a car with no fixed setup and no report is listed only when its gearing is odd (information).
    `shadow` = app/live/shadow.py verdicts (shadow mode, phase 2): each row gets it as `shadow` and `script` = reporting | silent (rolling, nothing from our script) | idle; a car
    with no fixed setup and no report is also listed when it is silent or its clock / signal is odd."""
    now = time.time()
    gearing, shadow = gearing or {}, shadow or {}
    with _lock:
        for k in [k for k, v in _reports.items() if now - v["at"] > LIVE_S]:
            del _reports[k]
        got = {(k[1], k[2]): dict(v) for k, v in _reports.items() if k[0] == server_id}
    out = []
    for slot, car in sorted(cars.items()):
        guid = (car or {}).get("driver_guid")
        if not guid:
            continue
        gear = gearing.get(slot) if (gearing.get(slot) or {}).get("guid") == guid else None   # (the gearing of the slot's previous driver is not this one's)
        rep = got.get((slot, guid))   # (a report of the slot's previous driver is not this one's)
        sh = shadow.get(slot) if (shadow.get(slot) or {}).get("guid") == guid else None
        ago = (sh or {}).get("moving_s_ago")
        script = "reporting" if rep else ("silent" if ago is not None and ago <= SILENT_S else "idle")
        wire_odd = bool(sh and (sh["clock"]["status"] == "odd" or sh["signal"]["status"] == "odd"))
        if rep:
            row = {"car_id": slot, **rep, "age_s": round(now - rep.pop("at"), 1)}
        else:
            fixed_name, _values, error = fixed_for(server_id, slot)
            if not (fixed_name or error or (gear and gear["status"] == "odd") or script == "silent" or wire_odd):
                continue
            row = {"car_id": slot, "guid": guid, "name": car.get("driver_name") or "", "fixed": fixed_name, "status": "no_report" if (fixed_name or error) else "free", "error": error,
                   "diffs": [], "cockpit": [], "missing": [], "compared": 0, "age_s": None, "declared": {}, "observed": []}
        row["gearing"], row["shadow"], row["script"] = gear, sh, script
        row["contradiction"] = bool(gear and gear["status"] == "odd" and row.get("fixed") and row["status"] == "ok")   # (not «incomplete»: the gear items may be the ones it did not report)
        out.append(row)
    return out


def script_status(server_id, slot, guid, moving_s_ago):
    with _lock:
        report = _reports.get((server_id, slot, guid))
        fresh = bool(report and time.time() - report["at"] <= LIVE_S)
    return "reporting" if fresh else ("silent" if moving_s_ago is not None and moving_s_ago <= SILENT_S else "idle")


def gear_groups(server_id: int, cars: dict) -> dict:
    """The `cars` of gearing.verdicts(): each car with its fixed setup name (the same grouping /admin/setup uses). Reads disk: call it off the event loop."""
    groups = {}
    for i, c in cars.items():
        name, _values, error = fixed_for(server_id, i)
        groups[i] = {**c, "setup": f"?unknown-{i}" if error else name}
    return groups
