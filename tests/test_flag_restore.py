"""A manager that restarts in the middle of a session starts green: the director's yellow / VSC / FCY of a moment ago is put back (app/racecontrol.py flag_plan / flag_do)."""
from types import SimpleNamespace

import pytest

from app import racecontrol as adapter
from app.config import settings
from app.live.racecontrol import RaceControl, restore_flag

SESSION = {"session_index": 1, "session_type": 3, "track": "imola", "track_config": "", "name": "Race"}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(adapter, "_flag_saved", {})
    monkeypatch.setattr(adapter, "_flag_looked", set())


def restart():
    """A new process: it remembers nothing of what the old one looked at or wrote (the file stays on the disk)."""
    adapter._flag_looked.clear()
    adapter._flag_saved.clear()


def cycle(sid, rc, session, now):
    todo = adapter.flag_plan(sid, rc, session, now)
    return todo and (todo[0], adapter.flag_do(sid, rc, todo[0], todo[1], now))


def test_a_vsc_survives_a_manager_restart_in_the_same_session():
    old = RaceControl(SESSION)
    old.set_flag("vsc", 80, grace_s=20, tolerance_kmh=5, now=1000.0)
    cycle(7, old, SESSION, 1000.0)   # (the first look only tries to restore: there is nothing yet)
    assert cycle(7, old, SESSION, 1001.0)[0] == "write"
    restart()
    new = RaceControl(SESSION)   # the manager restarted: a fresh state, green
    assert new.flag == "green"
    assert cycle(7, new, SESSION, 1015.0) == ("restore", True)
    assert (new.flag, new.pace_kmh, new.tolerance_kmh) == ("vsc", 80, 5)
    assert new.grace_end - new.vsc_start == 10, "a short fresh grace: the judges start from here"


def test_another_session_or_an_old_flag_is_not_brought_back():
    old = RaceControl(SESSION)
    old.set_flag("yellow", now=1000.0)
    cycle(8, old, SESSION, 1000.0); cycle(8, old, SESSION, 1001.0)
    other = {**SESSION, "session_index": 2}
    restart()
    fresh = RaceControl(other)
    assert cycle(8, fresh, other, 1010.0) == ("restore", False) and fresh.flag == "green", "the flag belongs to the session before"
    assert not adapter._flag_file(8).exists(), "and its file goes"
    restart()
    again = RaceControl(SESSION)
    cycle(8, again, SESSION, 1000.0); again.set_flag("yellow", now=1000.0)
    cycle(8, again, SESSION, 1001.0)
    restart()
    stale = RaceControl(SESSION)
    assert cycle(8, stale, SESSION, 1001.0 + 181) == ("restore", False) and stale.flag == "green", "older than 3 minutes: the director has moved on"


def test_green_clears_the_file_and_a_flag_set_meanwhile_is_not_overwritten():
    rc = RaceControl(SESSION)
    cycle(9, rc, SESSION, 1.0)
    rc.set_flag("fcy", 60, now=2.0)
    assert cycle(9, rc, SESSION, 2.0)[0] == "write" and adapter._flag_file(9).exists()
    assert adapter.flag_plan(9, rc, SESSION, 3.0) is None, "nothing changed: no disk"
    rc.set_flag("green", now=4.0)
    assert cycle(9, rc, SESSION, 4.0)[0] == "clear" and not adapter._flag_file(9).exists()
    director = RaceControl(SESSION)
    director.set_flag("yellow", now=5.0)
    assert restore_flag(director, {"flag": "vsc", "pace_kmh": 80, "at": 5.0}, 6.0) is False and director.flag == "yellow"


def test_it_waits_for_the_session_and_only_the_first_look_of_a_process_restores():
    old = RaceControl(SESSION)
    old.set_flag("yellow", now=1000.0)
    cycle(11, old, SESSION, 1000.0); cycle(11, old, SESSION, 1001.0)
    restart()
    new = RaceControl(SESSION)
    assert adapter.flag_plan(11, new, {}, 1010.0) is None and not getattr(new, "_restore_tried", False), "no session yet: the file is not touched"
    assert adapter._flag_file(11).exists()
    assert cycle(11, new, SESSION, 1011.0) == ("restore", True) and new.flag == "yellow"
    restarted = RaceControl(SESSION)   # the same session restarted inside this process (restart_session): a fresh state, the same key
    assert cycle(11, restarted, SESSION, 1020.0) == ("clear", False) and restarted.flag == "green", "never put back into a session that began under this manager"
    assert not adapter._flag_file(11).exists()
    assert restore_flag(RaceControl(SESSION), {"flag": "yellow", "at": 1030.0}, 1000.0) is False, "a saved time in the future (the clock went back) is not trusted"
    assert restore_flag(RaceControl(SESSION), ["not", "a", "dict"], 1000.0) is False


def test_garbage_files_never_break_the_start_and_a_second_restore_is_a_no_op():
    adapter._flag_file(12).parent.mkdir(parents=True, exist_ok=True)
    for junk in ('{"flag":', '[]', '{"flag": 123, "key": null}', '{"flag": "vsc", "pace_kmh": "fast", "at": "x"}'):
        adapter._flag_file(12).write_text(junk)
        restart()
        rc = RaceControl(SESSION)
        assert cycle(12, rc, SESSION, 1000.0) == ("restore", False) and rc.flag == "green", junk
    good = RaceControl(SESSION)
    good.set_flag("yellow", now=1000.0)
    cycle(12, good, SESSION, 1000.0); cycle(12, good, SESSION, 1001.0)
    restart()
    rc = RaceControl(SESSION)
    assert cycle(12, rc, SESSION, 1005.0) == ("restore", True) and rc.flag == "yellow"
    assert restore_flag(rc, {"flag": "fcy", "pace_kmh": 60, "at": 1005.0}, 1006.0) is False and rc.flag == "yellow", "a second restore changes nothing"


def test_a_strict_tolerance_of_zero_survives_the_restart():
    old = RaceControl(SESSION)
    old.set_flag("vsc", 80, grace_s=20, tolerance_kmh=0, now=1000.0)
    cycle(8, old, SESSION, 1000.0)
    assert cycle(8, old, SESSION, 1001.0)[0] == "write"
    restart()
    new = RaceControl(SESSION)
    assert cycle(8, new, SESSION, 1015.0) == ("restore", True)
    assert new.tolerance_kmh == 0, "0 is a valid tolerance: it must not become the default"


class _Field:
    """What acsp.field gives a caution: the progress of every car (a lap and a bit, so nobody is a lap down)."""
    def samples(self):
        return {c: SimpleNamespace(progress=5.0 - 0.01 * c, completed_laps=4) for c in (1, 2, 3)}


def test_a_nascar_caution_comes_back_as_a_plain_caution_behind_the_pace_car(monkeypatch):
    monkeypatch.setattr(adapter.supervisor, "get", lambda sid: SimpleNamespace(acsp=SimpleNamespace(field=_Field())))
    old = RaceControl(SESSION)
    old.set_pace_car(9, 100)
    old.configure_nascar(30)
    old.set_flag("yellow", field=_Field(), source="nascar")
    assert old.caution and old.pace_out and old.nascar is not None
    cycle(9, old, SESSION, 1000.0)
    assert cycle(9, old, SESSION, 1001.0)[0] == "write", "a caution is saved too (it was not before)"
    restart()
    new = RaceControl(SESSION)   # the manager restarted: no NASCAR engine, green
    new.set_pace_car(9, 100)
    assert new.flag == "green" and new.nascar is None
    assert cycle(9, new, SESSION, 1015.0) == ("restore", True)
    assert new.flag == "yellow" and new.caution is not None and new.caution.pace_only, "it keeps working as a plain caution: its own laps, the 'to go' and the green"
    assert new.pace_out, "the pace car keeps leading"
    assert any("SIGUE LA AMARILLA" in n["text"] for n in new.notices), "every driver is told"
    assert new.caution_laps == -1 and not new.caution_notified, "its own lap count starts here: the '2 to go' / '1 to go' notices and the green follow by themselves"


def test_a_caution_saved_by_a_director_yellow_without_a_pace_car_is_a_plain_yellow(monkeypatch):
    monkeypatch.setattr(adapter.supervisor, "get", lambda sid: SimpleNamespace(acsp=SimpleNamespace(field=_Field())))
    old = RaceControl(SESSION)
    old.set_flag("yellow", now=1000.0)
    cycle(10, old, SESSION, 1000.0)
    assert cycle(10, old, SESSION, 1001.0)[0] == "write"
    restart()
    new = RaceControl(SESSION)
    assert cycle(10, new, SESSION, 1015.0) == ("restore", True)
    assert new.flag == "yellow" and new.caution is None and not any("SIGUE LA AMARILLA" in n["text"] for n in new.notices)
