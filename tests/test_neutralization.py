"""Applied incident thresholds: shadow has no visible effects; live uses existing flags."""
from unittest.mock import Mock

import pytest

from app.live.field import Field
from app.live.racecontrol import RaceControl
from app.rulebook import Neutralization


def scenario(monkeypatch, mode="shadow", category="", count=3, stale=False):
    rc = RaceControl({"session_type": 3})
    rc.neutralization_rule = {**Neutralization(mode=mode, mode_by_category={"GT3": "FCY"}).model_dump(), "category": category}
    field = Field()
    clock = [0.0]
    monkeypatch.setattr("app.live.racecontrol.time.monotonic", lambda: clock[0])

    def feed(t, speed):
        clock[0] = t
        for c in range(count):
            field.update(c, .1, now=t - (20 if stale else 0))
        return rc.incident_step({c: speed for c in range(count)}, field, 1000 + t)

    feed(0, 180)
    return rc, feed


def test_shadow_pileup_records_evidence_without_commands_or_banners(monkeypatch):
    rc, feed = scenario(monkeypatch)
    setter = Mock(wraps=rc.set_flag)
    monkeypatch.setattr(rc, "set_flag", setter)
    for t in range(1, 8):
        assert feed(t, 0) == (None, [])
    setter.assert_not_called()
    assert rc.flag == "green" and not rc.notices and not rc.penalties
    d = rc.autoflags_view()["log"][-1]
    assert d["decision"] == "VSC" and d["kind"] == "pileup"
    assert d["cars"] == [0, 1, 2] and d["speeds"] == {0: 0, 1: 0, 2: 0}
    assert d["window_s"] == 10 and d["state"] == "green" and d["timestamp"] == 1006


@pytest.mark.parametrize("category, expected", [("GT3", "fcy"), ("", "vsc")])
def test_live_uses_category_and_existing_continuous_judge(monkeypatch, category, expected):
    rc, feed = scenario(monkeypatch, "live", category)
    for t in range(1, 8):
        feed(t, 0)
    assert rc.flag == expected and rc.pace_kmh == rc.pace_car_kmh
    assert rc.judging_continuously() and rc.vsc_id and not rc.caution


@pytest.mark.parametrize("mode, stale, killed", [("off", False, False), ("live", True, False), ("live", False, True)])
def test_off_stale_and_director_kill_do_nothing(monkeypatch, mode, stale, killed):
    rc, feed = scenario(monkeypatch, mode, stale=stale)
    if killed:
        rc.auto_off.add("neutralization")
    for t in range(1, 10):
        assert feed(t, 0) == (None, [])
    assert rc.flag == "green" and not rc.autoflags.log and not rc.penalties


def test_severe_live_without_pace_car_degrades_to_fcy(monkeypatch):
    rc, feed = scenario(monkeypatch, "live", count=5)
    rc.audit = Mock()
    for t in range(1, 8):
        feed(t, 0)
    assert rc.flag == "fcy"
    assert any(c.args == ("neutralization_degraded",) and c.kwargs["reason"] == "pace_unavailable" for c in rc.audit.call_args_list)
    assert rc.autoflags.log[-1]["decision"] == "SC"
    assert rc.autoflags.log[-1]["mode"] == "live"


def test_stale_gap_cannot_complete_sustained_stop(monkeypatch):
    rc, feed = scenario(monkeypatch, "live")
    feed(1, 0)
    feed(7, 0)
    assert rc.flag == "green" and not rc.autoflags.log


def test_applied_cache_uses_snapshot_and_category_not_edited_league():
    from sqlmodel import Session

    from app.db import engine
    from app.league import invalidate_rule_cache, neutralization_rule, neutralization_rule_cached
    from app.models import Championship, Event, Schedule, Server

    with Session(engine) as db:
        league = Championship(name="Neutralization cache", rulebook={"neutralization": {"mode": "live"}})
        db.add(league); db.commit(); db.refresh(league)
        server = Server(name="Neutralization cache", base_port=15555, session={
            "category": "GT3", "rulebook_snapshot": {"neutralization": {"mode": "shadow"}}})
        db.add(server); db.commit(); db.refresh(server)
        event = Event(title="Neutralization cache", league_id=league.id, data={})
        db.add(event); db.commit(); db.refresh(event)
        schedule = Schedule(server_id=server.id, event_id=event.id, state="running", start_at=0)
        db.add(schedule); db.commit()
        sid = server.id
        invalidate_rule_cache(sid)
        assert neutralization_rule_cached(sid) is None
        rule = neutralization_rule(sid)
        assert rule["mode"] == "shadow" and rule["category"] == "GT3"
        assert neutralization_rule_cached(sid) == rule
        schedule.state = "done"
        db.add(schedule); db.commit()
        invalidate_rule_cache(sid)
        assert neutralization_rule(sid)["mode"] == "live", "no event running = the server's own rules: live by default"


def test_isolated_slow_car_is_local_and_uses_applied_ratio_and_duration():
    from app.live.field import Sample
    from app.live.incidents import NeutralizationWatch
    w = NeutralizationWatch()
    rule = Neutralization(mode="shadow", slow_car={"pace_ratio": .7, "sustained_s": 2}).model_dump()

    def step(t, speeds):
        return w.step(t, {c: Sample(.1, 1, 0, t, 0) for c in speeds}, speeds, set(), True, rule)

    step(0, {0: 180, 1: 180})
    assert step(1, {0: 100, 1: 180}) is None
    assert step(2, {0: 100, 1: 180}) is None
    decision = step(3, {0: 100, 1: 180})
    assert decision["kind"] == "slow_car" and decision["cars"] == [0]
    assert step(4, {0: 100, 1: 180}) is None


@pytest.mark.parametrize("mode,killed", [("off", False), ("shadow", False), ("live", False), ("live", True)])
@pytest.mark.parametrize("flag", ["vsc", "fcy"])
@pytest.mark.parametrize("judge", ["pace", "pass"])
def test_neutralization_age_does_not_change_existing_judges(mode, killed, flag, judge):
    from app.live.field import Sample

    def drive(rule):
        rc = RaceControl({"session_type": 3})
        rc.neutralization_rule = rule
        if killed:
            rc.auto_off.add("neutralization")
        rc.set_flag(flag, 80, grace_s=5, now=1000)
        events = []
        for i in range(225):
            t = 10 + i * .2
            positions = {1: .5, 2: .49 if i < 15 else .51}
            if judge == "pace":   # (the speed judge only judges at sector lines: the cars must move along the lap)
                positions = {c: pos + i * .01 for c, pos in positions.items()}
            samples = {c: Sample(pos, 1, 0, t - .2, 0) for c, pos in positions.items()}
            speeds = {1: 100, 2: 100}
            events += getattr(rc, judge + "_tick")(samples, speeds, t, 1000 + t)
        return events, [{k: v for k, v in p.items() if k != "id"} for p in rc.penalties], list(rc.violations)

    baseline = drive({"mode": "off"})
    assert baseline[0] and baseline[1], "(a car with no reference lap is judged by its speed in a VSC as in an FCY)"
    assert drive(Neutralization(mode=mode, stale_telemetry_s=.1).model_dump()) == baseline


@pytest.mark.parametrize("later_stop, is_pileup", [(3, True), (5, False)])
def test_pileup_window_counts_recent_involved_cars_even_after_recovery(later_stop, is_pileup):
    from app.live.field import Sample
    from app.live.incidents import NeutralizationWatch
    w = NeutralizationWatch()
    rule = Neutralization(mode="shadow", spin={"stopped_s": 1},
                          pileup={"cars": 3, "window_s": 2}).model_dump()
    decisions = []
    for t in range(later_stop + 2):
        speeds = {0: 0 if t in (1, 2) else 180,
                  1: 0 if t >= later_stop else 180,
                  2: 0 if t >= later_stop else 180}
        d = w.step(t, {c: Sample(.1, 1, 0, t, 0) for c in speeds}, speeds, set(), True, rule)
        if d:
            decisions.append(d)
    assert (decisions[-1]["kind"] == "pileup") is is_pileup
    if is_pileup:
        assert decisions[-1]["cars"] == [0, 1, 2]
        assert decisions[-1]["events"][0]["t"] == 2


@pytest.mark.parametrize("recovery_ticks", [1, 3])
def test_same_pileup_is_not_repeated_within_window(recovery_ticks):
    from app.live.field import Sample
    from app.live.incidents import NeutralizationWatch

    watch = NeutralizationWatch()
    rule = Neutralization(mode="shadow", spin={"stopped_s": 1}).model_dump()
    decisions = []
    for t in range(10):
        speed = 180 if t == 0 or 3 <= t < 3 + recovery_ticks else 0
        speeds = {c: speed for c in range(3)}
        decision = watch.step(t, {c: Sample(.1, 1, 0, t, 0) for c in speeds},
                              speeds, set(), True, rule)
        if decision:
            decisions.append(decision)
    assert len(decisions) == 1
    assert decisions[0]["kind"] == "pileup"
    assert all(event["t"] == 2 for event in decisions[0]["events"].values())


def test_one_recovery_tick_does_not_rearm_car_after_window():
    from app.live.field import Sample
    from app.live.incidents import NeutralizationWatch

    watch = NeutralizationWatch()
    rule = Neutralization(mode="shadow", spin={"stopped_s": 1},
                          pileup={"window_s": 2}).model_dump()
    decisions = []
    for t in range(9):
        speed = 180 if t in (0, 3) else 0
        decision = watch.step(t, {0: Sample(.1, 1, 0, t, 0)}, {0: speed}, set(), True, rule)
        if decision:
            decisions.append(decision)
    assert len(decisions) == 1


@pytest.mark.parametrize("mode", ["shadow", "live"])
def test_severe_threshold_below_pileup_remains_local(monkeypatch, mode):
    rc, feed = scenario(monkeypatch, mode=mode, count=2)
    rc.neutralization_rule["severe"]["cars"] = 2
    rc.neutralization_rule["pileup"]["cars"] = 3
    setter = Mock(wraps=rc.set_flag)
    monkeypatch.setattr(rc, "set_flag", setter)
    for t in range(1, 8):
        assert feed(t, 0) == (None, [])
    setter.assert_not_called()
    assert rc.flag == "green" and not rc.penalties
    assert not rc.notices
    assert len(rc.autoflags.log) == 1
    decision = rc.autoflags.log[-1]
    assert decision["decision"] == "local"
    assert decision["mode"] == mode
    assert decision["cars"] == [0, 1]


def test_recovery_requires_distinct_fresh_ticks_and_can_rearm_after_window():
    from app.live.field import Sample
    from app.live.incidents import NeutralizationWatch, RECOVERY_TICKS

    watch = NeutralizationWatch()
    rule = Neutralization(mode="shadow", spin={"stopped_s": 1},
                          pileup={"window_s": 2}).model_dump()

    def step(t, speed, stamp=None):
        return watch.step(t, {0: Sample(.1, 1, 0, t if stamp is None else stamp, 0)},
                          {0: speed}, set(), True, rule)

    step(0, 180)
    step(1, 0)
    assert step(2, 0)
    step(3, 180)
    step(3.1, 180, stamp=3)
    assert 0 in watch.flagged
    for i in range(1, RECOVERY_TICKS):
        assert step(3 + i, 180) is None
    assert 0 not in watch.flagged
    step(5, 180)
    step(6, 0)
    assert step(7, 0)["cars"] == [0]


def test_additional_car_does_not_repeat_overlapping_pileup_within_window():
    from app.live.field import Sample
    from app.live.incidents import NeutralizationWatch

    watch = NeutralizationWatch()
    rule = Neutralization(mode="shadow", spin={"stopped_s": 1}).model_dump()
    decisions = []
    for t in range(7):
        speeds = {c: 0 if t >= (3 if c == 3 else 1) else 180 for c in range(4)}
        decision = watch.step(t, {c: Sample(.1, 1, 0, t, 0) for c in speeds},
                              speeds, set(), True, rule)
        if decision:
            decisions.append(decision)
    assert len(decisions) == 1 and decisions[0]["kind"] == "pileup"


@pytest.fixture
def green_race(monkeypatch):
    from app.live.field import Sample
    clock = [0.0]
    monkeypatch.setattr("app.live.racecontrol.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("app.live.racecontrol.time.time", lambda: 1000 + clock[0])
    rc = RaceControl({"session_type": 3})
    rc.neutralization_rule = Neutralization(mode="live", green_after_laps=2,
        green_clear_s=2, green_max_extra_laps=1).model_dump()
    field = Mock()
    rc.set_flag("vsc", 80, now=1000, source="incident")

    def feed(t, lap=5, speed=80, crossing=False, stale=False, car=1, epoch=1):
        clock[0] = t
        samples = {1: Sample(lap + .01, epoch, 0, t - (10 if stale else 0), 0, lap),
                   2: Sample(lap - .1, 1, 0, t, 0, lap - 1)}
        field.samples.return_value = samples
        field.snapshot.return_value = {c: s.progress for c, s in samples.items()}
        rc.incident_step({1: 80, 2: speed}, field, 1000 + t)
        if crossing:
            assert rc.green_if_due(car, field) is None
        return rc.take_green(field) if crossing else False

    return rc, field, feed


@pytest.mark.parametrize("flag", ["vsc", "fcy"])
def test_green_after_continuous_clear_track_and_countdown(green_race, flag):
    rc, _field, feed = green_race
    rc.set_flag(flag, 80, source="incident")
    for t in range(7):
        assert not feed(t, crossing=True)
    assert [n["text"] for n in rc.notices] == [f"{flag.upper()} TERMINA: verde en 5 s"]
    assert feed(7, crossing=True)
    assert rc.flag == "green" and not rc.penalties


def test_dirty_track_hands_off_once_without_forcing_even_after_recovery(green_race):
    rc, _field, feed = green_race
    rc.neutralization_rule["green_max_wait_s"] = 60
    feed(0)
    for t in range(1, 62):
        feed(t, speed=0)
    assert rc.flag == "vsc"
    assert len(rc.notices) == 1 and "Máximo" in rc.notices[0]["text"]
    for t in range(62, 75):
        assert not feed(t)
    assert rc.flag == "vsc" and len(rc.notices) == 1


@pytest.mark.parametrize("mode,killed", [("off", False), ("shadow", False), ("live", True)])
def test_green_shadow_off_and_kill_switch_emit_no_green(green_race, mode, killed):
    rc, _field, feed = green_race
    rc.neutralization_rule["mode"] = mode
    if killed:
        rc.auto_off.add("neutralization")
    setter = Mock(wraps=rc.set_flag)
    rc.set_flag = setter
    for t in range(9):
        feed(t, lap=5 + t // 2, crossing=t % 2 == 0)
    setter.assert_not_called()
    assert rc.flag == "vsc" and not rc.notices and not rc.penalties
    decisions = [d for d in rc.autoflags.log if d.get("op") == "green"]
    assert len(decisions) == (1 if mode == "shadow" else 0)
    if decisions:
        assert "habría vuelto a verde" in decisions[0]["text"]


def test_manual_green_cancels_and_new_neutralization_resets(green_race):
    rc, field, feed = green_race
    for t in range(3):
        feed(t)
    assert rc._green_go_at == 7
    rc.set_flag("green", field=field)
    assert not feed(3) and rc.flag == "green"
    rc.set_flag("fcy", 80, field=field, source="incident")
    for t in range(4, 11):
        assert not feed(t)
    assert feed(11, crossing=True) and rc.flag == "green"


def test_new_flag_while_active_restarts_clear_timer(green_race):
    rc, field, feed = green_race
    for t in range(3):
        feed(t)
    assert rc._green_go_at == 7
    rc.set_flag("fcy", 80, field=field, source="incident")
    for t in range(3, 10):
        assert not feed(t)
    assert feed(10, crossing=True) and rc.flag == "green"


@pytest.mark.parametrize("bad", ["stale", "pit", "prestart", "no_leader", "follower", "epoch"])
def test_invalid_leader_does_not_advance_green_count(green_race, bad):
    rc, field, feed = green_race
    for t in range(7):
        if bad == "pit":
            rc.report_pit(1, True, 1000 + t)
        feed(t, lap=0 if bad == "prestart" else 5 + t,
             stale=bad == "stale", car=2 if bad == "follower" else 1,
             epoch=t if bad == "epoch" else 1, crossing=bad != "no_leader")
        if bad == "no_leader":
            field.samples.return_value = {}
            assert rc.green_if_due(1, field) is None
    assert rc.flag == "vsc"


def test_stale_telemetry_interrupts_clear_interval(green_race):
    rc, _field, feed = green_race
    feed(0, crossing=True)
    feed(1)
    feed(2, lap=6, crossing=True, stale=True)
    feed(3, lap=6)
    assert not feed(4, lap=7, crossing=True)
    assert rc.flag == "vsc"


@pytest.mark.parametrize("flag", ["vsc", "fcy"])
@pytest.mark.parametrize("order", ["pace_first", "pass_first"])
def test_new_incident_neutralization_judges_share_one_penalty(monkeypatch, flag, order):
    from app.live.field import Sample
    rc, feed = scenario(monkeypatch, "live")
    rc.neutralization_rule["default_mode"] = flag.upper()
    for t in range(1, 8):
        feed(t, 0)
    assert rc.flag == flag
    sample = {1: Sample(5.1, 1, 0, 10, 0)}
    monkeypatch.setattr(rc.pacedelta, "step", lambda *args: [{"car": 1, "generation": 0, "speed_kmh": 150, "over_s": 2}])
    monkeypatch.setattr(rc.passjudge, "step", lambda *args: [("due", 1, 0)])
    judges = (rc.pace_tick, rc.pass_tick) if order == "pace_first" else (rc.pass_tick, rc.pace_tick)
    for judge in judges:
        judge(sample, {1: 150}, 10, rc.grace_end + 1)
    assert len(rc.penalties) == 1
    assert len(rc.violations) == 1


def test_auto_green_adapter_uses_current_telemetry_without_crossing_green(green_race, monkeypatch):
    from types import SimpleNamespace

    from app import racecontrol as adapter
    rc, field, feed = green_race
    cars = {1: {"velocity": [0, 0, 80 / 3.6]}, 2: {"velocity": [0, 0, 80 / 3.6]}}
    inst = SimpleNamespace(acsp=SimpleNamespace(field=field, cars=cars))
    monkeypatch.setattr(adapter, "_live", lambda sid: inst)
    say, actions = Mock(), Mock()
    monkeypatch.setattr(adapter, "_say", say)
    monkeypatch.setattr(adapter, "nascar_actions", actions)
    for t in range(8):
        feed(t, lap=5 + t // 2)
        adapter.auto_green(42, rc, 1)
    assert rc.flag == "vsc" and rc._green_due
    say.assert_not_called()
    actions.assert_not_called()
    assert rc.take_green(field) and rc.flag == "green"


def test_lap_packet_dispatches_existing_auto_green_for_virtual_neutralization(monkeypatch):
    from app import racecontrol as adapter
    from app.live import acsp
    from app.live import racecontrol as live
    client = acsp.ACSPClient(4242)
    client.session = {"session_type": 3}
    rc = RaceControl(client.session)
    rc.set_flag("fcy", 80, source="incident")
    monkeypatch.setattr(live, "state_of", lambda *args, **kw: rc)
    monkeypatch.setattr(live, "on_lap", lambda *args: (rc, []))
    monkeypatch.setattr(live, "on_cuts", lambda *args: None)
    monkeypatch.setattr(adapter, "plain_winner", lambda *args: None)
    def check_counter(*args):
        assert client.field.completed_laps[1] == 5
    auto_green = Mock(side_effect=check_counter)
    monkeypatch.setattr(adapter, "auto_green", auto_green)
    client._apply({"type": "lap_completed", "car_id": 1, "laptime_ms": 90000,
                   "cuts": 0, "leaderboard": [{"car_id": 1, "laps": 5}]})
    auto_green.assert_called_once_with(4242, rc, 1)


def test_virtual_green_still_applies_when_nascar_is_armed(green_race):
    from app.live.nascar import Nascar
    rc, _field, feed = green_race
    rc.nascar = Nascar(100)
    for t in range(8):
        feed(t, lap=5 + t // 2, crossing=True)
    assert rc.flag == "green"


def test_physical_sc_exit_is_not_taken_over_by_virtual_green(green_race):
    rc, _field, feed = green_race
    rc.pace_out = True
    for t in range(9):
        feed(t, lap=5 + t // 2, crossing=t % 2 == 0)
    assert rc.flag == "vsc" and not rc.notices


@pytest.mark.parametrize("progress", [[3.1, 4.999, 5.001], [4.1, 4.2, 4.3]])
def test_virtual_green_does_not_depend_on_leader_crossings(green_race, progress):
    rc, field, feed = green_race
    for t in range(8):
        assert rc.green_if_due(1, field) is None
        green = feed(t, lap=progress[t % len(progress)], crossing=True)
    assert green and rc.flag == "green"


@pytest.mark.parametrize("mode", ["shadow", "live"])
def test_severe_reuses_real_pace_car_route(monkeypatch, mode):
    rc, feed = scenario(monkeypatch, mode, count=5)
    # The pace car is connected and has recent session telemetry.
    rc.set_pace_car(4)
    rc.neutralization_rule["severe"]["cars"] = 4
    setter = Mock(wraps=rc.set_flag)
    monkeypatch.setattr(rc, "set_flag", setter)
    for t in range(1, 8):
        feed(t, 0)
    if mode == "shadow":
        setter.assert_not_called()
        assert not rc.notices and rc.pace_car_state()["mode"] == "wait"
    else:
        setter.assert_called_once()
        assert setter.call_args.args == ("yellow",)
        assert setter.call_args.kwargs["source"] == "incident"
        assert rc.caution.pace_only and rc.pace_car_state()["mode"] == "wait"
        for t in range(8, 20):
            feed(t, 0)
        assert setter.call_count == 1


@pytest.mark.parametrize("flag", ["vsc", "fcy"])
def test_severe_escalates_only_automatic_virtual_flags(monkeypatch, flag):
    for source in ("director", "incident"):
        rc, feed = scenario(monkeypatch, "live", count=5)
        rc.set_pace_car(4)
        rc.neutralization_rule["severe"]["cars"] = 4
        rc.set_flag(flag, 80, source=source)
        for t in range(1, 8):
            feed(t, 0)
        assert rc.flag == ("yellow" if source == "incident" else flag)


@pytest.mark.parametrize("blocked", ["kill", "formation", "practice", "stale_pace"])
def test_severe_deployment_guards(monkeypatch, blocked):
    rc, feed = scenario(monkeypatch, "live", count=5)
    rc.set_pace_car(9 if blocked == "stale_pace" else 4)
    rc.neutralization_rule["severe"]["cars"] = 4
    if blocked == "kill":
        rc.auto_off.add("neutralization")
    elif blocked == "formation":
        rc.formation = True
    elif blocked == "practice":
        rc.session_ref["session_type"] = 1
    setter = Mock(wraps=rc.set_flag)
    rc.set_flag = setter
    for t in range(1, 8):
        feed(t, 0)
    if blocked == "stale_pace":
        setter.assert_called_once()
        assert rc.flag == "fcy"
    else:
        setter.assert_not_called()
        assert rc.flag == "green"


def test_manual_green_cancels_sc_and_cooldown_prevents_chain(monkeypatch):
    rc, feed = scenario(monkeypatch, "live", count=5)
    rc.set_pace_car(4)
    rc.neutralization_rule["severe"]["cars"] = 4
    for t in range(1, 8):
        feed(t, 0)
    assert rc.flag == "yellow"
    rc.set_flag("green")
    assert rc.caution is None and rc.caution_lap(4, {}, 1008) is None
    for t in range(8, 34):
        feed(t, 180 if t < 11 else 0)
    assert rc.flag == "vsc" and rc.pace_car_state()["mode"] != "lead", "no second safety car (the cooldown): a car stopped again for 20 s brings the VSC"



def test_additional_cars_escalate_same_incident_to_severe(monkeypatch):
    from app.live.field import Sample
    rc = RaceControl({"session_type": 3})
    rc.neutralization_rule = Neutralization(mode="live", spin={"stopped_s": 1}).model_dump()
    rc.set_pace_car(9)
    field = Mock()
    for t in range(6):
        monkeypatch.setattr("app.live.racecontrol.time.monotonic", lambda: t)
        speeds = {c: 0 if t >= (3 if c >= 3 else 1) else 180 for c in range(5)}
        field.samples.return_value = {c: Sample(.1, 1, 0, t, 0) for c in [0, 1, 2, 3, 4, 9]}
        field.snapshot.return_value = {c: .1 for c in speeds}
        rc.incident_step(speeds, field, 1000 + t)
        if t == 2:
            assert rc.flag == "vsc"
    assert rc.flag == "yellow" and rc.pace_car_state()["mode"] == "wait"


def test_kill_switch_stops_automatic_sc_restart(monkeypatch):
    rc, feed = scenario(monkeypatch, "live", count=5)
    rc.set_pace_car(4)
    rc.neutralization_rule["severe"]["cars"] = 4
    for t in range(1, 8):
        feed(t, 0)
    rc.auto_off.add("neutralization")
    for _ in range(10):
        assert rc.caution_lap(4, {}, 1100) is None
    assert rc.flag == "yellow" and not rc.pace_car_in
    rc.set_flag("green")
    assert rc.flag == "green" and rc.caution is None
    assert rc.pace_car_state()["mode"] == "wait" and not rc.pace_car_in


@pytest.mark.parametrize("nascar", [False, True])
@pytest.mark.parametrize("via", ["yellow", "vsc", "fcy"])
def test_manual_green_returns_pace_car_without_restart(nascar, via):
    rc = RaceControl({"session_type": 3})
    if nascar:
        rc.configure_nascar(70)
    rc.set_pace_car(4)
    field = Mock()
    field.snapshot.return_value = {0: .5, 1: .4, 4: .6}
    rc.set_flag("yellow", field=field)
    rc.pace_deploy(field=field)
    if via != "yellow":
        rc.set_flag(via, 80, field=field)
    laps = rc.caution_laps
    rc.set_flag("green", field=field)
    assert rc.pace_car_state() == {"car": 4, "kmh": 120, "mode": "in"}
    assert not rc.pace_car_in and not rc.pace_car_pitted and not rc.pace_out
    assert rc.caution is None and rc.caution_laps == laps
    rc.set_flag("green")  # repeated green must not abandon the returning car
    rc.report_pit(0, True)
    rc.report_pit(4, False)
    assert rc.pace_car_state()["mode"] == "in"
    rc.report_pit(4, True)
    assert rc.pace_car_state()["mode"] == "in"
    assert not rc.pace_car_in and not rc.pace_car_pitted


@pytest.mark.parametrize("reset", ["yellow", "set_pace_car"])
def test_manual_green_return_is_cancelled_by_new_deployment(reset):
    rc = RaceControl()
    rc.set_pace_car(4)
    rc.set_flag("yellow")
    rc.pace_deploy()
    rc.set_flag("green")
    assert rc.pace_car_state()["mode"] == "in"
    if reset == "yellow":
        rc.set_flag("yellow")
        assert rc.pace_car_state()["mode"] == "in", "a yellow alone does not cancel the return (it would stop on the track)"
        rc.pace_deploy()
        assert rc.pace_car_state()["mode"] == "lead"
    else:
        rc.set_pace_car(5)
        assert rc.pace_car_state()["mode"] == "wait"


def test_manual_green_keeps_pace_car_returning_after_pit_reports(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("app.live.racecontrol.time.time", lambda: clock[0])
    rc = RaceControl()
    rc.set_pace_car(4)
    rc.set_flag("yellow")
    rc.pace_deploy()
    assert rc.pace_out
    rc.set_flag("green")
    assert rc.pace_car_state()["mode"] == "in"
    rc.report_pit(4, True)
    assert rc.pace_car_state()["mode"] == "in"
    clock[0] += 120
    assert rc.pace_car_state()["mode"] == "in"
    rc.report_pit(4, True)
    assert rc.pace_car_state()["mode"] == "in"
    assert not rc.pace_car_in and not rc.pace_car_pitted
    rc.set_flag("yellow")
    rc.pace_deploy()
    assert rc.pace_car_state()["mode"] == "lead"


def test_manual_green_without_pace_car():
    rc = RaceControl()
    rc.set_flag("yellow")
    rc.set_flag("green")
    assert rc.pace_car_state() is None


def test_automatic_sc_uses_existing_to_go_and_green(monkeypatch):
    rc, feed = scenario(monkeypatch, "live", count=5)
    rc.set_pace_car(4)
    rc.neutralization_rule["severe"]["cars"] = 4
    for t in range(1, 8):
        feed(t, 0)
    assert rc.caution.pace_only
    assert rc.pace_car_state()["mode"] == "wait"
    rc.pace_deploy()
    assert [rc.caution_lap(4, {}, 1100 + i) for i in range(2)] == [None, "two"]
    rc.restart_plan({0: .5, 1: .4, 2: .3, 3: .2, 4: .6}, 2)
    assert rc.caution_lap(4, {}, 1104) == "one"
    leader = rc.caution.restart[0]
    rc.go_armed = True
    assert rc.green_if_due(leader) is None  # waits for the physical pace car
    rc.report_pit(4, True, now=1105)
    assert rc.green_if_due(leader) == []
    assert rc.flag == "green" and rc.caution is None
    assert rc.pace_car_state()["mode"] == "in" and rc.pace_car_in


@pytest.mark.parametrize("flag", ["vsc", "fcy"])
@pytest.mark.parametrize("previous", ["counted", "two", "one"])
def test_escalated_sc_starts_own_caution_and_ignores_virtual_green(monkeypatch, flag, previous):
    rc, feed = scenario(monkeypatch, "live", count=5)
    rc.set_pace_car(4)
    rc.neutralization_rule["severe"]["cars"] = 4
    field = Mock()
    field.snapshot.return_value = {0: .5, 1: .4, 2: .3, 3: .2, 4: .6}
    rc.set_flag(flag, 80, source="incident", field=field)
    old_caution = rc.caution
    for i in range(5):
        rc.caution_lap(4, {}, 1000 + i)
    if previous != "counted":
        rc.restart_plan(field.snapshot(), 2 if previous == "two" else 1)
    # Virtual green counters have also progressed before the escalation.
    rc._green_laps = rc.neutralization_rule["green_after_laps"]
    rc._green_clear_since = rc._green_last_look = 0
    for t in range(1, 8):
        feed(t, 0)
    assert rc.flag == "yellow" and rc._neutralization_sc
    assert rc.caution is not old_caution
    assert rc.caution_laps == -1
    assert not rc.one_more and not rc.pace_car_in and not rc.caution_notified
    assert rc.pace_car_state()["mode"] == "wait"
    rc.pace_deploy()
    assert rc.vsc_id == 0 and rc._green_laps == -1
    for t in range(8, 20):
        feed(t, 80)
        assert rc.green_if_due(0, field) is None
    assert rc.flag == "yellow"
    if previous == "counted":
        # A blocked track reaches the warning only after six of the SC's own full laps.
        assert [rc.caution_lap(4, {0: 0}, 1100 + i) for i in range(7)] == [None] * 6 + ["warn"]
        assert rc.caution_laps == 6 and not rc.pace_car_in
        return
    # Partial crossing, then one full lap: now may 'two to go' be called.
    assert [rc.caution_lap(4, {}, 1100 + i) for i in range(2)] == [None, "two"]
    rc.restart_plan(field.snapshot(), 2)
    assert rc.caution_lap(4, {}, 1103) == "one"


def test_a_server_without_league_has_neutralization_live_and_its_own_settings_win():
    from sqlmodel import Session
    from app.db import engine
    from app.league import effective_rules, invalidate_rule_cache
    from app.models import Server
    with Session(engine) as db:
        server = Server(name="Neutralization server rules", base_port=15556, rules={"preset": "vrl-base", "neutralization": {"default_mode": "FCY"}})
        db.add(server); db.commit(); db.refresh(server)
        sid = server.id
        invalidate_rule_cache(sid)
        n = effective_rules(sid)["neutralization"]
        assert n["mode"] == "live" and n["default_mode"] == "FCY" and n["category"] == "vrl-base"
        server.rules = {"neutralization": {"mode": "off"}}
        db.add(server); db.commit()
        invalidate_rule_cache(sid)
        assert effective_rules(sid)["neutralization"]["mode"] == "off"


def test_a_nascar_server_never_gets_automatic_neutralization_and_a_category_preset_sets_the_mode():
    from sqlmodel import Session
    from app.db import engine
    from app.league import effective_rules, invalidate_rule_cache
    from app.models import Server
    with Session(engine) as db:
        server = Server(name="Neutralization nascar", base_port=15557, rules={"preset": "gt"}, session={"nascar": {"total": 100}})
        db.add(server); db.commit(); db.refresh(server)
        sid = server.id
        invalidate_rule_cache(sid)
        assert effective_rules(sid)["neutralization"]["mode"] == "off", "stages = NASCAR: its own cautions, whatever the preset"
        server.session = {}
        db.add(server); db.commit()
        invalidate_rule_cache(sid)
        n = effective_rules(sid)["neutralization"]
        assert n["mode"] == "live" and n["default_mode"] == "FCY" and n["category"] == "gt"
        server.rules = {"preset": "formula"}
        db.add(server); db.commit()
        invalidate_rule_cache(sid)
        assert effective_rules(sid)["neutralization"]["default_mode"] == "VSC"


@pytest.mark.parametrize("category, flag, pace", [("GT3", "fcy", 70), ("", "vsc", 55)])
def test_the_automatic_vsc_fcy_runs_with_the_servers_settings(monkeypatch, category, flag, pace):
    """Reglas del servidor: the pace of the flag, the grace and the penalty come from the rule (`vsc`), not from the pace car's speed and the defaults."""
    from app.rulebook import VscCfg
    rc, feed = scenario(monkeypatch, "live", category)
    rc.neutralization_rule["vsc"] = VscCfg(vsc_kmh=55, fcy_kmh=70, grace_s=9, penalty="none").model_dump()
    for t in range(1, 8):
        feed(t, 0)
    assert rc.flag == flag and rc.pace_kmh == pace != rc.pace_car_kmh
    assert rc.vsc_penalty["kind"] == "none"


def test_director_yellow_and_explicit_pace_deployment():
    rc = RaceControl({"session_type": 3})
    assert rc.pace_deploy() is None
    rc.set_pace_car(4)
    field = Mock()
    field.snapshot.return_value = {0: .5, 4: .6}
    rc.set_flag("yellow", field=field)
    assert rc.pace_car_state()["mode"] == "wait"
    rc.set_flag("green", field=field)
    actions = rc.pace_deploy(field=field)
    assert isinstance(actions, list)
    assert rc.flag == "yellow" and rc.pace_car_state()["mode"] == "lead"


def test_pace_teleport_releases_green_and_clears_on_reassignment_or_deployment():
    rc = RaceControl({"session_type": 3})
    field = Mock()
    field.snapshot.return_value = {0: .5, 1: .4, 4: .6}
    rc.set_pace_car(4)
    rc.pace_deploy(field=field)
    rc.restart_plan(field.snapshot(), 1)
    assert rc.pace_teleport()
    assert rc.pace_car_state()["mode"] == "tp" and not rc.pace_out
    rc.pace_car_pitted = False
    rc.go_armed = True
    assert rc.green_if_due(rc.caution.restart[0]) == []
    assert rc.flag == "green"
    rc.set_pace_car(4)
    assert rc.pace_car_state()["mode"] == "wait"
    rc.pace_deploy(field=field)
    rc.pace_teleport()
    assert rc.pace_car_state()["mode"] == "tp"
    rc.pace_deploy(field=field)
    assert rc.pace_car_state()["mode"] == "lead"


def test_a_new_yellow_while_the_pace_car_returns_keeps_it_returning_and_out_of_the_count():
    rc = RaceControl({"session_type": 3})
    field = Mock()
    field.snapshot.return_value = {0: .5, 4: .6}
    rc.set_pace_car(4)
    rc.pace_deploy(field=field)
    rc.set_flag("green", field=field)
    rc.set_flag("yellow", field=field)
    assert rc.pace_car_state()["mode"] == "in", "a yellow never leaves it parked on the track"
    rc.pace_deploy(field=field)
    assert rc.pace_to_pits() and rc.pace_car_state()["mode"] == "in"
    assert not rc._pace_leads(), "sent back to the pits: the caution counts the leader again"


def test_with_the_automatic_pace_car_every_yellow_brings_it_out_and_without_it_none_does():
    rc = RaceControl({"session_type": 3})
    field = Mock()
    field.snapshot.return_value = {0: .5, 4: .6}
    rc.set_pace_car(4)
    rc.set_flag("yellow", field=field, source="incident")
    assert rc.pace_car_state()["mode"] == "wait", "off by default"
    rc.set_flag("green", field=field)
    rc.auto_pace = True
    rc.set_flag("yellow", field=field, source="incident")
    assert rc.pace_car_state()["mode"] == "lead" and rc._pace_leads()
    rc.set_flag("green", field=field)
    assert rc.pace_car_state()["mode"] == "in"
    rc.set_flag("vsc", 80, field=field)
    assert rc.pace_car_state()["mode"] == "in", "a VSC is no yellow: it does not bring it out"
    rc.set_flag("yellow", field=field)
    rc.pace_car_in = True   # ("to go" called, then the panic)
    rc.pace_teleport()
    rc.set_flag("yellow", field=field)
    assert rc.pace_car_state()["mode"] == "lead", "the same caution's yellow again: it leads, not 'in'"


def test_in_a_nascar_race_every_yellow_brings_the_pace_car_out_and_elsewhere_only_the_button_does():
    field = Mock()
    field.snapshot.return_value = {0: .5, 4: .6}
    nascar = RaceControl({"session_type": 3})
    nascar.configure_nascar(70)
    nascar.set_pace_car(4)
    nascar.set_flag("yellow", field=field, source="incident")
    assert nascar.pace_car_state()["mode"] == "lead", "NASCAR: the yellow is the pace car"
    other = RaceControl({"session_type": 3})
    other.set_pace_car(4)
    other.set_flag("yellow", field=field)
    assert other.pace_car_state()["mode"] == "wait", "any other race: it waits for «Desplegar pace car» (or the automatic switch)"


@pytest.mark.parametrize("source", ["nascar", "director"])
def test_a_nascar_stage_yellow_and_the_red_flag_restart_yellow_bring_the_pace_car_out(source):
    field = Mock()
    field.snapshot.return_value = {0: .5, 4: .6}
    rc = RaceControl({"session_type": 3})
    rc.configure_nascar(70)
    rc.set_pace_car(4)
    if source == "director":   # (the restart after a red flag: app/racecontrol.py puts the yellow when the red is withdrawn)
        rc.red_ref = {"order": [0], "progress": {0: .5}, "lap": 3}
    rc.set_flag("yellow", field=field, source=source)
    assert rc.pace_car_state()["mode"] == "lead" and rc._pace_leads()


def test_the_rolling_start_is_not_a_second_deployment_in_nascar():
    rc = RaceControl({"session_type": 3})
    rc.configure_nascar(70)
    rc.set_pace_car(4)
    assert rc.start_formation() and rc.pace_car_state()["mode"] == "lead" and rc.formation



@pytest.mark.parametrize("flag", ["vsc", "fcy"])
def test_deploying_the_pace_car_ends_a_vsc_or_fcy(flag):
    field = Mock()
    field.snapshot.return_value = {0: .5, 4: .6}
    rc = RaceControl({"session_type": 3})
    rc.set_pace_car(4)
    rc.set_flag(flag, 80, field=field)
    assert rc.flag == flag and rc.pace_kmh == 80
    assert isinstance(rc.pace_deploy(field=field), list)
    assert rc.flag == "yellow" and rc.pace_kmh is None and rc.vsc_start == 0.0, "the VSC / FCY is over: nobody is judged on its pace or delta"
    assert rc.pace_car_state()["mode"] == "lead"


def test_pit_stops_count_once_per_visit_where_the_car_stood_still_and_keep_the_last_compound():
    from app.live import racecontrol as rcm
    rc = RaceControl({})
    rc.report_pit(3, True, 1000.0, kmh=80, stop={"cto": 2})
    rc.report_pit(3, False, 1004.0, stop={"cname": "M"})   # a drive-through at speed: not a stop
    assert rc.pit_stops.get(3, 0) == 0 and rc.tyre_now[3] == "M"
    rc.report_pit(3, True, 1100.0, kmh=80)
    rc.report_pit(3, True, 1103.0, kmh=0)                  # stood still
    rc.report_pit(3, False, 1120.0, stop={"cfrom": 2, "cto": 4})
    rc.report_pit(3, False, 1121.0)                        # a second «out» for the same visit counts nothing
    assert rc.pit_stops[3] == 1 and rc.tyre_now[3] == "4"   # (no name: the index)
    rc.report_pit(5, True, 2000.0, kmh=60)                 # car 5 is in the pit lane now
    lb = {"ConnectedDrivers": [{"CarInfo": {"CarID": 3}}, {"CarInfo": {"CarID": 5}}], "DisconnectedDrivers": []}
    rcm._states[9] = rc
    try:
        out = rcm.annotate_pits(9, rc.session_ref, lb)["ConnectedDrivers"]
    finally:
        rcm._states.pop(9, None)
    assert (out[0]["PitStops"], out[0]["TyreCompound"]) == (1, "4") and "PitStops" not in out[1] and "InPitLane" not in out[0] and out[1]["InPitLane"] is True


def test_the_last_pit_time_is_the_hubs_lane_time_of_a_visit_that_stopped_and_an_old_hub_leaves_none():
    from app.live import racecontrol as rcm
    rc = RaceControl({})
    rc.report_pit(3, True, 1000.0, kmh=0)
    rc.report_pit(3, False, 1030.0, stop={"lane": 31400, "guid": "76561"})
    rc.report_pit(5, True, 1000.0, kmh=80)
    rc.report_pit(5, False, 1010.0, stop={"lane": 9000})   # a drive-through: not a stop
    assert rc.pit_last_ms == {3: ("76561", 31400)}
    lb = {"ConnectedDrivers": [{"CarInfo": {"CarID": 3, "DriverGUID": "76561"}}, {"CarInfo": {"CarID": 5}}], "DisconnectedDrivers": []}
    rcm._states[9] = rc
    try:
        out = rcm.annotate_pits(9, rc.session_ref, lb)["ConnectedDrivers"]
    finally:
        rcm._states.pop(9, None)
    assert out[0]["LastPitTimeMs"] == 31400 and "LastPitTimeMs" not in out[1]
    lb = {"ConnectedDrivers": [{"CarInfo": {"CarID": 3, "DriverGUID": "otro"}}], "DisconnectedDrivers": []}
    rcm._states[9] = rc
    try:
        assert "LastPitTimeMs" not in rcm.annotate_pits(9, rc.session_ref, lb)["ConnectedDrivers"][0]   # another driver in the same slot
    finally:
        rcm._states.pop(9, None)
    rc.report_pit(3, True, 1100.0, kmh=0)
    rc.report_pit(3, False, 1130.0)                        # an old hub says no time: the previous stop's is not shown as this one's
    assert 3 not in rc.pit_last_ms
