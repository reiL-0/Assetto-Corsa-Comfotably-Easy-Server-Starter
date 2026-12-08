"""A league session loaded by hand counts like a scheduled one, and only a real load opens or closes it (app/hotleague.py)."""
import asyncio

import pytest
from sqlmodel import Session, select

from app import hotleague, league
from app.db import engine
from app.models import Championship, Event, Schedule, Server
from app.schemas.servers import SessionIn
from app.services import server_service


@pytest.fixture
def rig(monkeypatch):
    seen = []

    async def apply(sess, s, body, held=False):
        seen.append(body)
        return server_service.ApplyResult(restarted=body.restart)

    monkeypatch.setattr(server_service, "apply", apply)
    monkeypatch.setattr(league, "session_for", lambda sess, ev, at, notify=True: SessionIn(**{**ev.data, "locked": True}))
    with Session(engine) as sess:
        c, d, s = Championship(name="hot A"), Championship(name="hot B"), Server(name="hot", base_port=9990)
        sess.add_all([c, d, s])
        sess.commit()

        def load(**kw):
            body = SessionIn(name="x", track="t", cars=["c"], race_laps=3, **kw)
            asyncio.run(hotleague.apply(sess, s, body))
            return [(sc.state, sess.get(Event, sc.event_id).league_id, sess.get(Event, sc.event_id).count_only_league_id)
                    for sc in sess.exec(select(Schedule).where(Schedule.server_id == s.id).order_by(Schedule.id))]

        yield load, c.id, d.id, seen
        for row in sess.exec(select(Schedule).where(Schedule.server_id == s.id)):
            sess.delete(row)
        sess.commit()


def test_only_a_real_load_opens_and_closes_it(rig):
    load, a, b, seen = rig
    assert load(hot_league_id=a, restart=False) == [] and not seen[-1].locked, "an autosave on a stopped server changes nothing"
    assert load(hot_league_id=a, restart=True) == [("hot", a, None)] and seen[-1].locked and seen[-1].hot_league_id == a
    assert load(hot_league_id=a, restart=False) == [("hot", a, None)] and seen[-1].locked, "an autosave keeps the roster"
    assert load(hot_league_id=a, restart=True) == [("hot", a, None)], "a restart of the same one is the same window"
    assert load(restart=False) == [("hot", a, None)], "an autosave never closes it"
    assert load(hot_league_id=b, hot_practice=True, restart=True) == [("hotdone", a, None), ("hot", None, b)] and not seen[-1].locked
    assert load(restart=True) == [("hotdone", a, None), ("hotdone", None, b)]


def test_the_tick_counts_it_and_the_scheduled_event_before_stops_where_it_began(monkeypatch):
    import time

    from app import schedule
    now, got = time.time(), {}
    monkeypatch.setattr(league, "count_results", lambda sess, sc, ev, until: got.__setitem__(sc.id, until))
    with Session(engine) as sess:
        ev = Event(title="hot count", league_id=1)
        sess.add(ev)
        sess.commit()
        rows = [Schedule(event_id=ev.id, server_id=777, start_at=now - 600, state="done", duration_min=5),
                Schedule(event_id=ev.id, server_id=777, start_at=now - 100, state="hotdone", result=str(now - 50)),
                Schedule(event_id=ev.id, server_id=777, start_at=now - 40, state="hot")]
        sess.add_all(rows)
        sess.commit()
        ids = [r.id for r in rows]
        try:
            asyncio.run(schedule.tick(now))
            assert [got[i] for i in ids] == pytest.approx([now - 100, now - 50, now])
            assert not [r for r in schedule.list_schedules(sess) if r.id in ids[1:]]
        finally:
            for r in rows:
                sess.delete(r)
            sess.delete(ev)
            sess.commit()
