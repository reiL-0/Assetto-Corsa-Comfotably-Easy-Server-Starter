"""Pure functions: one ACSP event in, a description of the infraction out (or None). No network, no database."""

import math

from app.live import acsp

# ponytail: the speed unit of CLIENT_EVENT is not verified against a real server (km/h assumed) and these cut-offs are guesses that only
# keep touch-and-go noise out. Tune them from the recorded incidents of the shadow phase.
WALL_MIN_SPEED = 15.0
CONTACT_MIN_SPEED = 5.0


BEHIND_DEG = 35.0  # the other car is within this angle of where I am heading: I was driving into it
SAME_WAY_DEG = 70.0  # and it was going roughly the same way as me (a rear-end hit, not a head-on)
PAIR_S = 0.1  # two samples count as the same instant when taken this close (acServer sends every car in one tick)
MOVING = 3.0  # m/s: a car slower than this is not "driving into" anything


def _angle(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Degrees between two flat vectors (180 if one has no length)."""
    na, nb = math.hypot(*a), math.hypot(*b)
    if not na or not nb:
        return 180.0
    return math.degrees(math.acos(max(-1.0, min(1.0, (a[0] * b[0] + a[1] * b[1]) / (na * nb)))))


def at_contact(trail_a, trail_b, point: list) -> tuple[dict, dict, float] | None:
    """The two cars' states when they touched, looked up in their position trails ((time, pos, velocity) samples).
    acServer reports a contact 1.5-2.5 s after it happened, so the *current* positions are already past it. Take the pair of samples taken
    within PAIR_S of each other that are closest to each other and to the contact point. -> (state_a, state_b, time) or None."""
    best = None
    for ta, pa, va in trail_a:
        for tb, pb, vb in trail_b:
            if abs(ta - tb) > PAIR_S:
                continue
            score = math.hypot(pa[0] - pb[0], pa[2] - pb[2]) + 0.5 * math.hypot((pa[0] + pb[0]) / 2 - point[0], (pa[2] + pb[2]) / 2 - point[2])
            if best is None or score < best[0]:
                best = (score, {"pos": pa, "velocity": va}, {"pos": pb, "velocity": vb}, (ta + tb) / 2)
    return best[1:] if best else None


def closing_kmh(trail_a, trail_b, point: list) -> float | None:
    """How fast the two cars were moving relative to each other when they touched (km/h), from their position trails; None when there is no pair of samples.
    The `speed` of the server's collision event is the reporting car's own speed, not the impact: a car at 21 km/h next to one going the same way is a touch, not a crash."""
    m = at_contact(trail_a, trail_b, point)
    if not m:
        return None
    (a, b) = m[0], m[1]
    return math.hypot(a["velocity"][0] - b["velocity"][0], a["velocity"][2] - b["velocity"][2]) * 3.6


def at_fault(a: dict, b: dict) -> tuple[int | None, str]:
    """Who ran into whom from each car's last `car_update` ({pos, velocity}; x/z are the ground plane, speed in m/s).
    -> (0 if `a` is to blame, 1 if `b`, None if unclear, why). Only a clear rear-end hit is blamed; a side-by-side touch is left to the stewards.
    ponytail: positions are the last ~5 Hz sample, so a very light touch can read the wrong way; judge with the evidence, not just this."""
    for i, (me, other) in enumerate(((a, b), (b, a))):
        v = (me["velocity"][0], me["velocity"][2])
        to_other = (other["pos"][0] - me["pos"][0], other["pos"][2] - me["pos"][2])
        if math.hypot(*v) >= MOVING and _angle(v, to_other) <= BEHIND_DEG and _angle(v, (other["velocity"][0], other["velocity"][2])) <= SAME_WAY_DEG:
            return i, "venía detrás y avanzando hacia el otro auto"
    return None, "contacto lateral o poco claro: lo decide el comisario"


def detect(event: dict) -> dict | None:
    """-> {kind, car_id, other_car_id, speed, value, world_pos} for a wall hit, a contact or a lap with cuts."""
    t = event["type"]
    if t == "client_event":
        env = event["event_type"] == acsp.COLLISION_WITH_ENV
        if (env or event["event_type"] == acsp.COLLISION_WITH_CAR) and event["speed"] >= (WALL_MIN_SPEED if env else CONTACT_MIN_SPEED):
            return {"kind": "wall" if env else "contact", "car_id": event["car_id"], "other_car_id": event["other_car_id"],
                    "speed": event["speed"], "value": 0, "world_pos": event["world_pos"]}
    elif t == "lap_completed" and event["cuts"]:
        return {"kind": "cuts", "car_id": event["car_id"], "other_car_id": None, "speed": 0.0, "value": event["cuts"], "world_pos": []}
    return None
