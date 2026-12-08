"""Endurance `long_pit_s` (race, shared cars): whoever gets into a car before that many seconds have passed since its driver left is held in the pits. The hub brakes it (`pit_hold` of
race-state, stage STAGE, with the seconds left); the manager's own positions are the backstop: a car that drives off its box before the time is up gets one drive-through (the flag ledger).
Memory only: a manager restart lets the car go."""
import math
import time

STAGE = 8          # of `pit_hold` (the knockout's are 2 and 3, the single-run qualifying 9, the F1 regroup 0)
STILL_KMH = 5.0
AWAY_M = 20.0
MOVING_KMH = 10.0
GRACE_S = 3.0      # leaving this close to the end is not sanctioned (the hub learns the end by polling)


def on_event(client, event: dict, now: float | None = None) -> None:
    now = time.time() if now is None else now
    t = event["type"]
    if t == "new_session":
        client.long_pit = {}
        return
    rules = client.endurance_rules or {}
    rule = rules.get("long_pit_s", 0)
    car_id = event.get("car_id")
    if not rule or (client.session or {}).get("session_type") != 3 or car_id not in client.board.shared or car_id in rules.get("spectator_cars", ()) or _is_pace(client, car_id) or now < client.session_t0:   # (before the lights nobody swaps: no stop to serve)
        return
    h = client.long_pit.get(car_id)
    if t == "connection_closed":
        if not h or h["until"] <= now:   # (the one held leaving again does not start the count over)
            client.long_pit[car_id] = {"until": now + rule, "in": False}
        else:
            h["in"] = False
    elif t == "new_connection" and not event.get("answer") and h:
        h.update({"in": True, "box": None, "moving": 0, "done": False})
    elif t == "car_update" and h and h["in"] and h["until"] - now > GRACE_S:
        v, pos = event.get("velocity") or (0, 0, 0), event["pos"]
        kmh = math.hypot(v[0], v[2]) * 3.6
        if h["box"] is None:
            if kmh < STILL_KMH and any(pos):   # (where it appeared; a car never seen standing is never sanctioned)
                h["box"] = tuple(pos)
            return
        h["moving"] = h["moving"] + 1 if kmh > MOVING_KMH and math.dist(pos[:3], h["box"][:3]) > AWAY_M else 0
        if h["moving"] >= 2 and not h["done"]:   # (tried again while it cannot be written down: the driver not yet known, a full ledger)
            h["done"] = _sanction(client, car_id, int(h["until"] - now), now)


def _is_pace(client, car_id: int) -> bool:
    """The pace car, whoever of its slot's drivers is in it: never held, never sanctioned."""
    from app.gridtimes import pace_guid
    pace = pace_guid(client.server_id)
    return bool(pace) and pace in {str((client.cars.get(car_id) or {}).get("driver_guid") or ""), *client.board.slot_guids.get(car_id, ())}


def _sanction(client, car_id: int, left: int, now: float) -> bool:
    from app.live import racecontrol
    rc = racecontrol.state_of(client.server_id, True, client.session)
    if not rc:
        return False
    with racecontrol._lock:
        return rc._flag_sanction("long_pit", car_id, {"ladder": [0], "unserved_s": max(10, left)}, now, conduct=False)


def view(client, now: float | None = None) -> dict | None:
    """`pit_hold` of race-state while somebody is being held, else None."""
    now = time.time() if now is None else now
    held = sorted((c, h) for c, h in list(getattr(client, "long_pit", {}).items()) if h["in"] and h["until"] > now and not _is_pace(client, c))
    if not held or (client.session or {}).get("session_type") != 3:
        return None
    return {"stage": STAGE, "cars": [c for c, _ in held], "left": [math.ceil(h["until"] - now) for _, h in held]}
