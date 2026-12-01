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


def _entry_setups(text: str) -> dict | None:
    """{car slot: FIXED_SETUP} of an entry_list.ini."""
    p = _parser()
    try:
        p.read_string(text)
    except configparser.Error:
        return None
    out = {}
    for sec in p.sections():
        m = re.fullmatch(r"CAR_(\d{1,3})", sec)
        fixed = (p[sec].get("FIXED_SETUP") or "").strip() if m else ""
        if fixed:
            out[int(m.group(1))] = fixed
    return out


def fixed_for(server_id: int, car_id: int) -> tuple[str | None, dict | None, str | None]:
    """(setup name, its values, error) of the slot: (None, None, None) when the slot has no fixed setup. Reads disk: call it outside any lock."""
    entries = _cached(Path(settings.data_dir) / "instances" / str(server_id) / "cfg" / "entry_list.ini", _entry_setups)
    if entries is None:
        return None, None, "entry_list.ini unreadable"
    name = entries.get(car_id)
    if not name:
        return None, None, None
    if not SETUP_FILE.fullmatch(name):
        return name, None, "odd FIXED_SETUP name"
    values = _cached(content.setups_dir() / name, setup_values)
    if not values:
        return name, None, "setup file missing or unreadable"
    return name, values, None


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


def publish(server_id: int, car_id: int, guid: str, name: str, fixed_name: str | None, verdict: dict, editable, state, digest, spinners: dict, occupant) -> bool:
    """Keep the result unless the slot is no longer that Steam ID's (`occupant()` = who is in it now, read just before writing): a late report of the previous driver never replaces the new one's.
    (The ACSP event loop does not take this lock, so the check is not atomic; it does not need to be: each driver has its own key, and listing() reads the current occupant's.)"""
    with _lock:
        if occupant() != guid:
            return False
        _reports[(server_id, car_id, guid)] = {"guid": guid, "name": name, "fixed": fixed_name, **verdict, "editable": editable, "state": state, "hash": digest, "spinners": dict(spinners), "at": time.time()}
    return True


def listing(server_id: int, cars: dict, gearing: dict | None = None) -> list[dict]:
    """Every connected car of the server (`cars` = the ACSP client's {slot: {driver_guid, driver_name}}), with its last live report, or `no_report` when its slot has a fixed setup and nothing fresh came.
    `gearing` = app/live/gearing.py verdicts ({slot: {guid, status, gears, ...}}): each row gets it as `gearing` (its own field: it never replaces the setup's status) and `contradiction` when the
    signed setup says it matches while the wire shows another gearing; a car with no fixed setup and no report is listed only when its gearing is odd (information)."""
    now = time.time()
    gearing = gearing or {}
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
        if rep:
            row = {"car_id": slot, **rep, "age_s": round(now - rep.pop("at"), 1)}
        else:
            fixed_name, _values, error = fixed_for(server_id, slot)
            if not (fixed_name or error or (gear and gear["status"] == "odd")):
                continue
            row = {"car_id": slot, "guid": guid, "name": car.get("driver_name") or "", "fixed": fixed_name, "status": "no_report" if (fixed_name or error) else "free", "error": error,
                   "diffs": [], "cockpit": [], "missing": [], "compared": 0, "age_s": None}
        row["gearing"] = gear
        row["contradiction"] = bool(gear and gear["status"] == "odd" and row.get("fixed") and row["status"] == "ok")   # (not «incomplete»: the gear items may be the ones it did not report)
        out.append(row)
    return out
