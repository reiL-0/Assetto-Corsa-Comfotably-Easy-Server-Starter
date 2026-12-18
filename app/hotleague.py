"""A league session loaded by hand («en caliente»), without scheduling it: it works as a scheduled league event (closed roster, the league's rules, its results counted) and nothing is announced.

It is one `Schedule` per server in the state "hot" (a state no reminder, announcement, wake window, overlap check or listing looks at), with a derived `Event` naming the league. It opens and closes only with a
REAL load (a start / restart), never with the panel's autosave. Stopping the server, loading anything else or a scheduled event closes it ("hotdone", `result` = when): its results are counted up to that moment.
"""

from __future__ import annotations

import asyncio
import time

from fastapi import HTTPException
from sqlmodel import Session, select

from app import league
from app.models import Championship, Event, Schedule, Server
from app.schemas.servers import SessionIn
from app.services import server_service


def current(sess: Session, server_id: int) -> Schedule | None:
    return sess.exec(select(Schedule).where(Schedule.server_id == server_id, Schedule.state == "hot")).first()


def close(sess: Session, server_id: int) -> None:
    if sc := current(sess, server_id):
        sc.state, sc.result = "hotdone", str(time.time())
        sess.add(sc)
        sess.commit()


_locks: dict[int, asyncio.Lock] = {}   # one load at a time per server (the manager is one process); taken OUTSIDE server_service's own lock, never inside


async def apply(sess: Session, s: Server, body: SessionIn, held: bool = False):
    async with _locks.setdefault(s.id, asyncio.Lock()):
        return await _apply(sess, s, body, held)


async def _apply(sess: Session, s: Server, body: SessionIn, held: bool):
    server_id, cur = s.id, current(sess, s.id)
    cur_ev = sess.get(Event, cur.event_id) if cur else None
    want = body.hot_league_id
    same = bool(want and cur_ev and (cur_ev.league_id or cur_ev.count_only_league_id) == want and bool(cur_ev.count_only_league_id) == body.hot_practice)
    applied, ev, data = body, None, None
    if want and (body.restart or same):   # (an autosave on a stopped server keeps the form as it is: the roster comes in when it is loaded)
        c = sess.get(Championship, want)
        if not c or c.archived_at:
            raise HTTPException(422, "that league does not exist or is archived")
        data = body.model_dump(mode="json", exclude={"restart", "admin_password", "hot_league_id", "hot_practice", "rulebook_snapshot", "rulebook_revision", "rulebook_league_id", "rulebook_event_id"})
        data = {k: v for k, v in data.items() if not (k in ("cuts_rule", "drs_rule") and v is None)}   # (present = it overrides the league's)
        ev = cur_ev
        if not same:
            ev = Event(title=body.name, data=data, derived=True, league_id=None if body.hot_practice else want, count_only_league_id=want if body.hot_practice else None)
            sess.add(ev)
            sess.commit()
    try:
        if ev is not None and not body.hot_practice:
            asked = Event(id=ev.id, title=ev.title, data=data, league_id=want)   # (not the stored row: it only changes if the load goes through)
            applied = league.session_for(sess, asked, time.time(), notify=False).model_copy(
                update={"restart": body.restart, "admin_password": body.admin_password, "hot_league_id": want, "hot_practice": False})
        result = await server_service.apply(sess, s, applied, held)
    except Exception:
        if ev is not None and not same:
            sess.rollback()
            sess.delete(ev)
            sess.commit()
        raise
    if body.restart and result.start_error:
        close(sess, server_id)   # (what ran was stopped and nothing started)
    elif result.restarted:
        if not same:
            close(sess, server_id)
        if ev is not None:
            ev.data = data
            sc = (current(sess, server_id) if same else None) or Schedule(event_id=ev.id, server_id=server_id, start_at=time.time(), reminders=[], state="hot", loaded=True)
            sc.rulebook_snapshot = applied.rulebook_snapshot.model_dump(mode="json") if applied.rulebook_snapshot else None
            sess.add_all([ev, sc])
            sess.commit()
    return result


async def start(sess: Session, s: Server) -> bool:
    """«Start» of a server whose stored session names a league and has no window open: it is loaded as such (roster, rules, counted). False = a plain start."""
    saved = s.session or {}
    if not saved.get("hot_league_id") or current(sess, s.id):
        return False
    result = await apply(sess, s, SessionIn.model_validate({**saved, "restart": True}, context={"stored": True}))
    if result.start_error:
        raise result.start_error
    return True
