"""Conservative, process-local anti-cheat actions.

Only the rules below are actionable. Missing reports, clocks, jumps, freezes,
gearing, development and informational observations are never rules.

Kick (setting `kick`) needs, on top of the persistence and the two warnings: practice or qualifying (a race only warns: the stewards get the metric), a driver not in the exempt list
(Setting `anticheat_exempt`, a list of Steam IDs: acServer's own admins cannot be told apart over ACSP), the slot still that driver's, and a server whose circuit breaker has not tripped
(two drivers kicked for the same rule in 5 minutes = the rule is probably wrong or a script update broke it: the server drops to warn for an hour). ai / abs / tc come only from the `shadow`
object of trainer v14+, and setup_diff from the signed report of v13+: there is no version to check on the wire, the rule cannot exist on an older script.
"""
import logging
import threading
import time

from app import metrics
from app.config import settings
from app.models import Setting

try:
    from app import anticheat_log
except ImportError:
    anticheat_log = None

log = logging.getLogger(__name__)
RULES = frozenset({"ai", "abs", "tc", "setup_diff"})
_started = time.monotonic()
_lock = threading.RLock()
_states = {}
_app_states = {}
_app_kicks = {}
_app_tripped = {}
_app_rules = {}
_grace = {}
REPORT_EVERY_S = 30   # the trainer reports at least this often
KICK_AFTER_WARNS_S = 30   # s of persistence after the second warning before the kick
BREAKER_N, BREAKER_WINDOW_S, BREAKER_HOLD_S = 2, 300, 3600
_kicks: dict = {}      # (server id, rule) -> monotonic times of kicks
_tripped: dict = {}    # server id -> monotonic time the breaker tripped
PRACTICE_QUALY = (1, 2)   # ACSP session types where kick may act


def mode(sess, server_id):
    row = sess.get(Setting, "anticheat_action")
    value = (row.value or {}).get(str(server_id), "warn") if row and isinstance(row.value, dict) else "warn"
    return value if value in ("off", "warn", "kick") else "off"


def exempt(sess, guid):
    row = sess.get(Setting, "anticheat_exempt")
    return bool(row and isinstance(row.value, list) and guid in row.value)


def effective(server_id, action, now):
    """The action in force: a tripped breaker holds `kick` down to `warn` for BREAKER_HOLD_S."""
    if action == "kick" and now - _tripped.get(server_id, -BREAKER_HOLD_S) < BREAKER_HOLD_S:
        return "warn"
    return action


def status(server_id, car_id, guid):
    """For /admin/setup: {state watching|warned|kicked, rule, strikes} of the driver's worst rule, or None when nothing is being counted."""
    with _lock:
        state = _states.get((server_id, guid, car_id)) or {}
        rank = {"kicked": 2, "warned": 1, "watching": 0}
        best = None
        for rule, e in state.items():
            s = "kicked" if e.get("kicked") else ("warned" if e["warnings"] else "watching")
            if best is None or rank[s] > rank[best["state"]]:
                best = {"state": s, "rule": rule, "strikes": e["count"]}
        return best


def reset_slot(server_id, car_id):
    with _lock:
        for states in (_states, _app_states):
            for key in list(states):
                if key[0] == server_id and key[2] == car_id:
                    del states[key]


def clear_apps(server_id):
    with _lock:
        for key in list(_app_states):
            if key[0] == server_id:
                del _app_states[key]
        _app_rules.pop(server_id, None)


def new_session(server_id):
    with _lock:
        _grace[server_id] = time.monotonic()
        for states in (_states, _app_states):
            for key in list(states):
                if key[0] == server_id:
                    del states[key]


def rules_for(verdict, observed):
    rules = {o.get("key") for o in observed if o.get("level") == "odd" and o.get("key") in {"ai", "abs", "tc"}}
    if verdict.get("status") == "diff" and verdict.get("diffs"):
        rules.add("setup_diff")
    return rules


def feed(server_id, guid, car_id, name, verdict, observed, action, version, occupant):
    now = time.monotonic()
    key = (server_id, guid, car_id)
    with _lock:
        for other in list(_states):
            if other[0] == server_id and other[2] == car_id and other != key:
                del _states[other]
        if action == "off" or occupant() != guid or now - max(_started, _grace.get(server_id, _started)) < 60:
            _states.pop(key, None)
            return
        rules = rules_for(verdict, observed)
        state = _states.setdefault(key, {})
        for rule in list(state):
            if rule not in rules:
                del state[rule]
        for rule in rules:
            entry = state.setdefault(rule, {"first": now, "last": now, "count": 1, "warnings": 0, "name": name})
            if now - entry["last"] >= 20:
                entry["last"] = now
                entry["count"] += 1
            entry["version"] = version
            entry["action"] = action


def feed_apps(server_id, guid, car_id, name, required, apps, occupant):
    now = time.monotonic()
    key = (server_id, guid, car_id)
    signature = (tuple(required.apps), required.mode) if required else None
    with _lock:
        if _app_rules.get(server_id) != signature:
            for k in list(_app_states):
                if k[0] == server_id:
                    del _app_states[k]
            _app_rules[server_id] = signature
        for k in list(_app_states):
            if k[0] == server_id and k[2] == car_id and k != key:
                del _app_states[k]
        if not required or occupant() != guid or now - max(_started, _grace.get(server_id, _started)) < 60:
            _app_states.pop(key, None)
            return
        missing = {app for app in required.apps if (apps or {}).get(app) == "missing"}
        state = _app_states.setdefault(key, {})
        for app in list(state):
            if app not in missing:
                del state[app]
        for app in missing:
            entry = state.setdefault(app, {"first": now, "last": now, "count": 1, "warnings": 0, "name": name})
            if now - entry["last"] >= 20:
                entry["last"] = now
                entry["count"] += 1
            entry["action"] = required.mode


def tick(instances):
    """Send due warnings on the ACSP event loop; stale evidence never acts."""
    from app.live.acsp import encode_send_chat
    now = time.monotonic()
    live = {inst.server_id: inst for inst in instances if inst.acsp}
    with _lock:
        for states, is_app in ((_states, False), (_app_states, True)):
            for (sid, guid, car_id), state in list(states.items()):
                inst = live.get(sid)
                if not inst or (inst.acsp.cars.get(car_id) or {}).get("driver_guid") != guid:
                    del states[(sid, guid, car_id)]
                    continue
                for rule, entry in list(state.items()):
                    if entry.get("kicked"):
                        continue
                    if now - entry["last"] > 60:
                        del state[rule]
                        continue
                    if entry["count"] < 3 or entry["last"] - entry["first"] < 60:
                        continue
                    if entry["warnings"] == 0 or (entry["warnings"] == 1 and now - entry["warn_at"] >= 15):
                        text = ("required app missing / falta aplicación requerida: " + rule) if is_app else {"ai": "AI driving / conducción IA", "abs": "ABS forbidden / ABS prohibido", "tc": "TC forbidden / TC prohibido", "setup_diff": "locked setup differs / setup bloqueado diferente"}[rule]
                        inst.acsp.send(encode_send_chat(car_id, "Anti-cheat: " + text))
                        metrics.enqueue(sid, "anticheat_warn", guid=guid, name=entry["name"], track=rule)   # (the rule is text: `value` is a float column, a string there made the insert fail and the warning never reached the metrics)
                        entry["warnings"] += 1
                        entry["warn_at"] = now
                    elif entry["warnings"] >= 2 and now - entry["warn_at"] >= KICK_AFTER_WARNS_S and now - entry["last"] <= 2 * REPORT_EVERY_S:   # (the evidence is still arriving: a driver who went silent is not kicked on old reports)
                        _maybe_kick(inst, sid, guid, car_id, rule, entry, now, is_app)


def _maybe_kick(inst, sid, guid, car_id, rule, entry, now, is_app=False):
    """Called under _lock, after two warnings and KICK_AFTER_WARNS_S more of the same rule. Reads the exempt list (a short query) just before acting."""
    from sqlmodel import Session
    from app.db import engine
    from app.live.acsp import encode_kick_user
    action = entry.get("action")
    if is_app:
        if action == "kick" and now - _app_tripped.get(sid, -BREAKER_HOLD_S) < BREAKER_HOLD_S:
            action = "warn"
    else:
        action = effective(sid, action, now)
    if action != "kick":
        return
    if (inst.acsp.session or {}).get("session_type") not in PRACTICE_QUALY:   # (a race: the warnings stand, the stewards decide)
        if not entry.get("alerted"):
            metrics.enqueue(sid, "anticheat_race_alert", guid=guid, name=entry["name"], value=rule)
            entry["alerted"] = True   # (one alert, not one per tick; it may still be kicked if the session turns into a practice)
        return
    try:
        with Session(engine) as sess:
            if exempt(sess, guid):
                entry["kicked"] = True
                return
    except Exception:
        log.exception("anti-cheat exempt list unreadable for server %s: no kick", sid)
        return
    if (inst.acsp.cars.get(car_id) or {}).get("driver_guid") != guid:   # (the slot changed hands since the last look)
        return
    inst.acsp.send(encode_kick_user(car_id))
    entry["kicked"] = True
    metrics.enqueue(sid, "anticheat_kick", guid=guid, name=entry["name"], track=rule)
    kicks, tripped = (_app_kicks, _app_tripped) if is_app else (_kicks, _tripped)
    hits = [t for t in kicks.get((sid, rule), []) if now - t <= BREAKER_WINDOW_S] + [now]
    kicks[(sid, rule)] = hits
    if len(hits) >= BREAKER_N:
        tripped[sid] = now
        metrics.enqueue(sid, "anticheat_breaker", value=rule)


def notice(acsp, car_id):
    from app.live.acsp import encode_send_chat
    url = settings.public_url.rstrip("/")
    message = "Anti-cheat: se registran datos técnicos (setup, desarrollo, reloj). Technical car data is recorded."
    if url:
        message += " " + url + "/legal#datos"
    acsp.send(encode_send_chat(car_id, message))


async def notice_on_connection(acsp, car_id, guid):
    """Read configuration off the UDP loop and verify the slot before sending."""
    import asyncio
    from sqlmodel import Session
    from app import csp
    from app.db import engine
    from app.models import Server

    def enabled():
        with Session(engine) as sess:
            server = sess.get(Server, acsp.server_id)
            if not server:
                return False
            trainer = csp.server_listed(acsp.server_id, settings.csp_trainer_servers) and "trainer" not in csp.scripts_off(server.csp_off)
            return trainer or mode(sess, acsp.server_id) != "off"

    try:
        if await asyncio.to_thread(enabled) and (acsp.cars.get(car_id) or {}).get("driver_guid") == guid:
            notice(acsp, car_id)
    except Exception:
        log.exception("anti-cheat connection notice failed for server %s", acsp.server_id)
