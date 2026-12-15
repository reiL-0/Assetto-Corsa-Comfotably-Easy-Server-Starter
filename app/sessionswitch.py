"""The one door for NEXT_SESSION / RESTART_SESSION, and the guard against the connections that never finish entering.

acServer drops both commands in silence (and does not end a practice or qualifying whose time is over) while any car has a connection and has not sent its
first update (`main.StallSessionSwitch`). A duplicated connection that never completes its entry does that for ever (FUN, 2026-12-14: a 15 min practice ran
58 min, 17 restarts of the scheduler did nothing, five clicks on «next session» did nothing, and when the block was lifted by hand the piled-up commands
skipped two sessions in 10 s). A kick does not remove such a car (acServer only asks the client to leave).

So, per server:
- ONE change at a time: a second request while one is in progress is refused (`SwitchBusy`, HTTP 409), and a manual one just after a change too (COOLDOWN_S).
- The request waits (WAIT_LOADING_S: a driver who is really loading finishes by himself), then marks the cars still blocking as «entered» in acServer's
  memory (`HasSentFirstUpdate`: only the stall check reads it, and the car's real first update sets it anyway; only for the known build, see gridtimes).
- After lifting a block acServer may move by itself (the session was over): it is given a moment, and only if it did not, ONE packet goes out and its NEW_SESSION
  is waited for. Never a second packet: a packet that arrives late is what made the double jump.
- `watch_forever` lifts the block of a practice / qualifying that is over (+OVERDUE_S) without anybody asking; acServer then ends it by itself. Races are not touched.
- `ghost_tick` (every GHOST_EVERY_S) removes the duplicate connection of a driver who is already in with another car (same GUID, never entered, GHOST_AFTER_S
  seen by every sweep): Conn = nil. A car nobody else is driving is never removed.
"""

from __future__ import annotations

import asyncio
import logging
import struct
import time

from app import gridtimes, supervisor
from app.live import acsp

log = logging.getLogger("acm.sessionswitch")

CAR_NAME = 8             # main.Car.Driver.Name (string: pointer, length)
CAR_GUID = 32            # main.Car.Driver.Guid (string: pointer, length)
CAR_CONN = 180           # main.Car.Conn (pointer, 0 = no connection)
CAR_FIRST_UPDATE = 736   # main.Car.HasSentFirstUpdate (bool). DWARF of acServer 1.15, read-only for everything but `StallSessionSwitch` and the first update
WAIT_LOADING_S = 15.0    # a driver that is really loading gets this long before his car counts as blocked
SELF_MOVE_S = 1.5        # after lifting a block: acServer may end the session by itself
CONFIRM_S = 5.0          # how long the NEW_SESSION of our packet is waited for
COOLDOWN_S = 5.0         # after a change, a manual one is refused this long (a second click is not a second session)
OVERDUE_S = 20.0         # the watchdog: a practice / qualifying this long past its time is blocked
WATCH_EVERY_S = 5.0
GHOST_EVERY_S = 30.0     # the sweep of duplicated ghosts
GHOST_AFTER_S = 90.0     # a duplicate that has not entered this long (seen by every sweep since) is removed; a driver loading mods is well under it
POLL_S = 1.0             # how often the blocking cars are looked at while waiting

_state: dict[int, dict] = {}   # server id -> {"busy": bool, "done": monotonic of the last change, "task": the running task}
_loop: asyncio.AbstractEventLoop | None = None
_ghost_seen: dict[tuple, float] = {}   # (server id, car pointer, guid) -> monotonic of the first sweep that saw it as a duplicate that has not entered
_ghost_last = 0.0


class SwitchRefused(Exception):
    """The change cannot be carried out (HTTP 409): `previous` with no earlier session or with an acServer whose memory is not the known one."""


class SwitchBusy(Exception):
    """A change is already being carried out for this server (or one just finished and the request is a manual one)."""


def _cars(mem) -> list[dict]:
    """Every car with a connection: [{ptr, slot, name, guid, entered}]. Raises ValueError if the memory is not what we think."""
    ptr, n, _ = struct.unpack("<III", mem.read(gridtimes.CARS, 12))
    if not ptr or not 0 < n <= gridtimes.MAX_SLOTS:
        raise ValueError(f"main.Cars header looks wrong: ptr={ptr:#x} len={n}")

    def text(at: int) -> str:
        np_, nl = struct.unpack("<II", mem.read(at, 8))
        return mem.read(np_, nl).decode("utf-8", "replace") if np_ and 0 < nl < 64 else ""

    out = []
    for p in struct.unpack(f"<{n}I", mem.read(ptr, 4 * n)):
        if p and struct.unpack("<I", mem.read(p + CAR_CONN, 4))[0]:
            out.append({"ptr": p, "slot": mem.read(p + gridtimes.CAR_SESSION_ID, 1)[0], "name": text(p + CAR_NAME),
                        "guid": text(p + CAR_GUID), "entered": bool(mem.read(p + CAR_FIRST_UPDATE, 1)[0])})
    return out


def blockers(mem) -> list[dict]:
    """The cars with a connection that has not sent its first update: [{ptr, slot, name, ...}]."""
    return [c for c in _cars(mem) if not c["entered"]]


def ghosts(mem) -> list[dict]:
    """The blockers whose driver (same GUID) is already in with another car: a duplicate connection, not a driver who is loading."""
    cars = _cars(mem)
    inside = {c["guid"] for c in cars if c["entered"] and c["guid"]}
    return [c for c in cars if not c["entered"] and c["guid"] in inside]


def _look(inst) -> list[dict] | None:
    """The blocking cars of a running server, [] if none, None if its memory cannot be read (a build that is not the known one, or a read that failed)."""
    try:
        if not getattr(inst, "pid", None) or not gridtimes.known_binary(inst.pid, getattr(inst, "started_at", None)):
            return None
        mem = gridtimes.Mem(inst.pid)
        try:
            return blockers(mem)
        finally:
            mem.close()
    except (OSError, ValueError, struct.error) as e:
        log.warning("server %s: acServer's memory could not be read: %s", inst.server_id, e)
        return None


def _lift(inst, cars: list[dict]) -> None:
    """Mark those cars as «entered». Read back; whoever is no longer blocked is not an error."""
    mem = gridtimes.Mem(inst.pid)
    try:
        for c in cars:
            mem.write(c["ptr"] + CAR_FIRST_UPDATE, b"\x01")
    finally:
        mem.close()
    log.warning("server %s: connections that never finished entering were marked as entered so the session can change: %s",
                inst.server_id, ", ".join(f"{c['slot']} {c['name'] or '?'}" for c in cars))


def _index(inst) -> int | None:
    """main.CurrentSessionIndex of a server whose memory we know, else None."""
    try:
        if not getattr(inst, "pid", None) or not gridtimes.known_binary(inst.pid, getattr(inst, "started_at", None)):
            return None
        mem = gridtimes.Mem(inst.pid)
        try:
            return struct.unpack("<i", mem.read(gridtimes.CURRENT_INDEX, 4))[0]
        finally:
            mem.close()
    except (OSError, struct.error) as e:
        log.warning("server %s: the session index could not be read: %s", inst.server_id, e)
        return None


def _set_index(inst, value: int) -> None:
    mem = gridtimes.Mem(inst.pid)
    try:
        mem.write(gridtimes.CURRENT_INDEX, struct.pack("<i", value))
    finally:
        mem.close()


def _send(inst, kind: str, back: int | None) -> bool:
    """Send the packet. `previous` is a NEXT_SESSION that finds the index two below the session we are in (NextSession adds one): written right before the packet and only if
    the session is still the one the request saw. False = it is not (acServer changed session by itself): nothing is sent. If the packet cannot be sent the index is put back.
    ponytail: read and write are two accesses to /proc/pid/mem (no compare-and-swap there): if acServer ends the session in those microseconds the write lands on the new one."""
    if kind != "previous":
        inst.acsp.send(_packet(kind))
        return True
    if not getattr(inst, "pid", None):
        return False
    mem = gridtimes.Mem(inst.pid)
    try:
        if struct.unpack("<i", mem.read(gridtimes.CURRENT_INDEX, 4))[0] != back:
            return False
        mem.write(gridtimes.CURRENT_INDEX, struct.pack("<i", back - 2))
        try:
            inst.acsp.send(_packet(kind))
        except BaseException:
            mem.write(gridtimes.CURRENT_INDEX, struct.pack("<i", back))
            raise
        return True
    finally:
        mem.close()


async def _alive(inst) -> bool:
    return supervisor.get(inst.server_id) is inst and inst.running and inst.acsp is not None


def _packet(kind: str) -> bytes:
    return acsp.encode_restart_session() if kind == "restart" else acsp.encode_next_session()


async def _unblock(inst, cars: list[dict], before: float) -> str | None:
    """Wait for the blocking cars to come in by themselves, lift the ones that do not. "gone" (the server stopped), "moved" (acServer changed session by itself
    once unblocked: nothing must be sent) or None (the packet may go out)."""
    t0, cleared = time.monotonic(), False
    while cars:
        if time.monotonic() - t0 >= WAIT_LOADING_S:
            await asyncio.to_thread(_lift, inst, cars)
            cleared = True
            break
        await asyncio.sleep(POLL_S)
        if not await _alive(inst):
            return "gone"
        cars = await asyncio.to_thread(_look, inst)
    if cleared:
        await asyncio.sleep(SELF_MOVE_S)
        if inst.acsp.session_started != before:
            log.info("server %s: acServer changed session by itself once unblocked; nothing was sent", inst.server_id)
            return "moved"
    return None


async def _confirm(inst, before: float) -> str:
    """"confirmed" (a NEW_SESSION came after our packet), "gone" or "unconfirmed" (it did not: the packet is NOT sent again)."""
    end = time.monotonic() + CONFIRM_S
    while time.monotonic() < end:
        if inst.acsp.session_started != before:
            return "confirmed"
        await asyncio.sleep(0.2)
        if not await _alive(inst):
            return "gone"
    log.warning("server %s: the packet was sent and no new session was seen in %s s (not sent again)", inst.server_id, CONFIRM_S)
    return "unconfirmed"


async def request(server_id: int, kind: str, source: str = "manual", wait: bool = False) -> dict:
    """Ask for a session change. `kind`: "next" | "restart" | "previous" (the session before this one, with its configured length: NEXT_SESSION with the index set back; not from the first session); `source`: "manual" (the panel: refused during the cooldown) | "auto" (the manager itself). Raises `SwitchBusy`.
    Nobody blocking (the usual case): the packet goes out before this returns, as it always did. Somebody blocking: the wait and the unblocking happen after (`queued`).
    With `wait` the outcome is awaited and returned ("confirmed" | "moved" | "unconfirmed" | "gone"); otherwise it is followed in the background."""
    inst = supervisor.get(server_id)
    if not inst or not inst.running or not inst.acsp:
        raise LookupError("server not running or ACSP plugin not connected")
    st = _state.setdefault(server_id, {"busy": False, "done": 0.0, "task": None})
    if st["busy"]:
        raise SwitchBusy("a session change is already being carried out")
    if source == "manual" and time.monotonic() - st["done"] < COOLDOWN_S:
        raise SwitchBusy("the session just changed")
    st["busy"] = True   # (no await between the check above and here: one change at a time on the loop)
    back = None
    try:
        before = inst.acsp.session_started
        if kind == "previous":
            back = await asyncio.to_thread(_index, inst)
            if back is None or back < 1:
                raise SwitchRefused("there is no earlier session to go back to (first session, or acServer's memory is not the known build)")
        cars = await asyncio.to_thread(_look, inst)
        if not cars and not _send(inst, kind, back):
            raise SwitchRefused("the session changed by itself; nothing was sent")
    except BaseException:
        st["busy"] = False
        raise

    async def go() -> str:
        try:
            out = await _unblock(inst, cars, before) if cars else None
            if out is None:
                if cars and not await asyncio.to_thread(_send, inst, kind, back):
                    out = "moved"
                else:
                    out = await _confirm(inst, before)
                    if out == "unconfirmed" and back is not None and await asyncio.to_thread(_index, inst) == back - 2:
                        await asyncio.to_thread(_set_index, inst, back)   # nobody used the index we wrote: put it back
                        log.warning("server %s: previous_session was not confirmed; the session index was put back", server_id)
            log.info("server %s: %s_session (%s): %s", server_id, kind, source, out)
            return out
        finally:
            st["busy"], st["done"], st["task"] = False, time.monotonic(), None

    if wait:
        return {"outcome": await go()}
    st["task"] = asyncio.create_task(go())
    return {"queued": True} if cars else {}


def fire(server_id: int, kind: str) -> None:
    """For code that is not async (racecontrol): the manager's own change, from any thread. Never raises."""
    def done(fut) -> None:
        if not fut.cancelled() and (e := fut.exception()) and not isinstance(e, (SwitchBusy, SwitchRefused, LookupError)):
            log.error("server %s: %s_session failed: %r", server_id, kind, e)
        elif not fut.cancelled() and e:
            log.info("server %s: %s_session not carried out: %s", server_id, kind, e)
    if _loop is None:   # (before the manager's loop is running, as in a test that calls it bare: the old direct send)
        inst = supervisor.get(server_id)
        if inst and inst.acsp:
            inst.acsp.send(_packet(kind))
        return
    asyncio.run_coroutine_threadsafe(request(server_id, kind, source="auto"), _loop).add_done_callback(done)


def _remove(inst, cars: list[dict]) -> None:
    """Cut the connection out of acServer's car (Conn = nil): the slot is freed and the same GUID may come back. acServer does not tell the plugin nor the other
    clients (measured on the local simulator, 5 scenarios, no crash); the manager's own sweep drops the car from its board."""
    mem = gridtimes.Mem(inst.pid)
    try:
        for c in cars:
            mem.write(c["ptr"] + CAR_CONN, b"\0\0\0\0")
    finally:
        mem.close()
    log.warning("server %s: duplicated connections of a driver already in were removed: %s",
                inst.server_id, ", ".join(f"{c['slot']} {c['name'] or '?'}" for c in cars))


def _ghosts_of(inst) -> list[dict] | None:
    try:
        if not getattr(inst, "pid", None) or not gridtimes.known_binary(inst.pid, getattr(inst, "started_at", None)):
            return None
        mem = gridtimes.Mem(inst.pid)
        try:
            return ghosts(mem)
        finally:
            mem.close()
    except (OSError, ValueError, struct.error) as e:
        log.warning("server %s: acServer's memory could not be read: %s", inst.server_id, e)
        return None


async def ghost_tick(now: float | None = None) -> None:
    """Every GHOST_EVERY_S: remove the duplicate connections of a driver who is already in, once they have gone GHOST_AFTER_S without entering. Only duplicates:
    a car nobody else is driving is never removed (it only gets the unblock of the watchdog)."""
    now = time.monotonic() if now is None else now
    seen_now = set()
    for inst in supervisor.live():
        if _state.get(inst.server_id, {}).get("busy"):
            continue
        cars = await asyncio.to_thread(_ghosts_of, inst)
        if not cars:
            continue
        old = []
        for c in cars:
            k = (inst.server_id, c["ptr"], c["guid"])
            seen_now.add(k)
            if now - _ghost_seen.setdefault(k, now) >= GHOST_AFTER_S:
                old.append(c)
        if old:
            await asyncio.to_thread(_remove, inst, old)
            for c in old:
                _ghost_seen.pop((inst.server_id, c["ptr"], c["guid"]), None)
    for k in [k for k in _ghost_seen if k not in seen_now]:   # entered, left or removed: forgotten
        del _ghost_seen[k]


async def watch_tick(now: float | None = None) -> None:
    """Lift the block of a practice / qualifying that is over and has not ended (the case that started all this). Not a race."""
    now = time.time() if now is None else now
    for inst in supervisor.live():
        s = inst.acsp.session or {}
        minutes = s.get("time_min") or 0
        if s.get("session_type") not in (1, 2) or not minutes or _state.get(inst.server_id, {}).get("busy"):
            continue
        if now - inst.acsp.session_t0 < minutes * 60 + OVERDUE_S:
            continue
        cars = await asyncio.to_thread(_look, inst)
        if cars:
            await asyncio.to_thread(_lift, inst, cars)


async def watch_forever() -> None:
    global _loop, _ghost_last
    _loop = asyncio.get_running_loop()
    while True:
        try:
            await watch_tick()
            if time.monotonic() - _ghost_last >= GHOST_EVERY_S:
                _ghost_last = time.monotonic()
                await ghost_tick()
        except Exception:
            log.exception("session switch watchdog failed")
        await asyncio.sleep(WATCH_EVERY_S)
