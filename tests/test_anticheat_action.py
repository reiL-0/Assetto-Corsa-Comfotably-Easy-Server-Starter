from types import SimpleNamespace

import pytest

from app import anticheat_action as action


@pytest.fixture(autouse=True)
def reset(monkeypatch):
    action._states.clear()
    action._grace.clear()
    monkeypatch.setattr(action, "_started", -1000)
    monkeypatch.setattr(action.metrics, "enqueue", lambda *a, **kw: None)
    yield
    action._states.clear()


def test_closed_rules():
    assert action.RULES == {"ai", "abs", "tc", "setup_diff"}
    assert action.rules_for({"status": "ok"}, [{"key": "gearing", "level": "odd"}, {"key": "ai", "level": "info"}]) == set()


def test_persistence_and_clean_reset(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(action.time, "monotonic", lambda: now[0])
    sent = []
    acsp = SimpleNamespace(cars={1: {"driver_guid": "g"}}, send=sent.append)
    inst = SimpleNamespace(server_id=1, acsp=acsp)
    def feed(observed):
        action.feed(1, "g", 1, "driver", {"status": "ok"}, observed, "warn", None, lambda: "g")
    odd = [{"key": "ai", "level": "odd"}]
    feed(odd)
    now[0] += 30
    feed(odd)
    action.tick([inst])
    assert not sent
    feed([])
    now[0] += 30
    feed(odd)
    now[0] += 30
    feed(odd)
    now[0] += 30
    feed(odd)
    action.tick([inst])
    assert len(sent) == 1
    now[0] += 15
    action.tick([inst])
    assert len(sent) == 2


def test_off_missing_and_slot_reuse(monkeypatch):
    monkeypatch.setattr(action.time, "monotonic", lambda: 100.0)
    odd = [{"key": "ai", "level": "odd"}]
    action.feed(1, "g", 1, "", {}, odd, "off", None, lambda: "g")
    assert not action._states
    action.feed(1, "g", 1, "", {}, [], "warn", None, lambda: "g")
    assert not action._states[(1, "g", 1)]
    action.feed(1, "h", 1, "", {}, odd, "warn", None, lambda: "h")
    assert (1, "g", 1) not in action._states


def _kick_world(monkeypatch, session_type, exempt=False):
    now = [100.0]
    monkeypatch.setattr(action.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(action, "exempt", lambda _s, _g: exempt)
    sent = []
    acsp = SimpleNamespace(cars={1: {"driver_guid": "g"}, 2: {"driver_guid": "h"}}, send=sent.append, session={"session_type": session_type})
    inst = SimpleNamespace(server_id=1, acsp=acsp)
    return now, sent, inst


def _drive(now, inst, guid="g", car=1, rounds=7):
    odd = [{"key": "tc", "level": "odd"}]
    for _ in range(rounds):   # 7 x 25 s: 3 reports and 60 s, the warnings at T and T+15 s, then 30 s more
        action.feed(1, guid, car, "d", {}, odd, "kick", None, lambda: guid)
        action.tick([inst])
        now[0] += 25


def test_kick_only_after_warnings_in_practice(monkeypatch):
    now, sent, inst = _kick_world(monkeypatch, 1)
    _drive(now, inst)
    assert len(sent) == 3 and sent[-1] != sent[0]   # two chat warnings, then the kick packet
    assert action._states[(1, "g", 1)]["tc"]["kicked"]


def test_race_only_warns_and_exempt_never_kicked(monkeypatch):
    now, sent, inst = _kick_world(monkeypatch, 3)
    _drive(now, inst)
    assert len(sent) == 2
    action._states.clear()
    now, sent, inst = _kick_world(monkeypatch, 1, exempt=True)
    _drive(now, inst)
    assert len(sent) == 2


def test_breaker_drops_server_to_warn(monkeypatch):
    action._kicks.clear(); action._tripped.clear()
    now, sent, inst = _kick_world(monkeypatch, 1)
    _drive(now, inst, "g", 1)
    _drive(now, inst, "h", 2)
    assert 1 in action._tripped
    assert action.effective(1, "kick", now[0]) == "warn"
    action._kicks.clear(); action._tripped.clear()


def test_no_kick_on_old_reports_and_race_alert_does_not_block_a_later_kick(monkeypatch):
    now, sent, inst = _kick_world(monkeypatch, 3)
    _drive(now, inst)   # a race: two warnings and the stewards' alert
    inst.acsp.session = {"session_type": 1}
    _drive(now, inst, rounds=2)
    assert action._states[(1, "g", 1)]["tc"].get("kicked")   # the session became a practice: now it may act
    action._states.clear()
    now, sent, inst = _kick_world(monkeypatch, 1)
    odd = [{"key": "tc", "level": "odd"}]
    for _ in range(5):
        action.feed(1, "g", 1, "d", {}, odd, "kick", None, lambda: "g"); action.tick([inst]); now[0] += 25
    now[0] += 55   # reports stop after the second warning; the old entry is still inside its 60 s
    action.tick([inst])
    assert not action._states.get((1, "g", 1), {}).get("tc", {}).get("kicked") and len(sent) == 2


def test_required_apps_only_explicit_missing_and_separate_mode(monkeypatch):
    from app.rulebook import RequiredApps
    action._app_states.clear(); action._app_rules.clear(); action._app_tripped.clear()
    now, sent, inst = _kick_world(monkeypatch, 1)
    required = RequiredApps(apps=["lua/foo"], mode="kick")
    for report in (None, {}, {"lua/foo": "?"}):
        action.feed_apps(1, "g", 1, "d", required, report, lambda: "g")
        assert not action._app_states.get((1, "g", 1), {})
    for _ in range(7):
        action.feed_apps(1, "g", 1, "d", required, {"lua/foo": "missing"}, lambda: "g")
        action.feed(1, "g", 1, "d", {}, [{"key": "tc", "level": "odd"}], "off", None, lambda: "g")
        action.tick([inst]); now[0] += 25
    assert len(sent) == 3
    action.feed_apps(1, "g", 1, "d", None, {}, lambda: "g")
    assert not action._app_states


def test_league_override_list_excludes_required_apps():
    from app.league import rulebook_overrides, server_detectors
    from app.models import Server
    from app.rulebook import Rulebook
    rb = Rulebook.model_validate({"detectors": {"required_apps": {"apps": ["lua/league"], "mode": "kick"}}})
    assert "required_apps" not in rulebook_overrides(rb)
    server = Server(name="test", rules={"detectors": {"required_apps": {"apps": ["lua/server"]}}})
    assert server_detectors(server)[0].required_apps.apps == ["lua/server"]


def test_required_apps_warn_does_not_disable_anticheat_kick(monkeypatch):
    from app.rulebook import RequiredApps
    action._app_states.clear(); action._app_rules.clear(); action._states.clear()
    action._kicks.clear(); action._tripped.clear()
    now, sent, inst = _kick_world(monkeypatch, 1)
    required = RequiredApps(apps=["lua/foo"], mode="warn")
    for _ in range(7):
        action.feed_apps(1, "g", 1, "d", required, {"lua/foo": "missing"}, lambda: "g")
        action.feed(1, "g", 1, "d", {}, [{"key": "tc", "level": "odd"}], "kick", None, lambda: "g")
        action.tick([inst]); now[0] += 25
    assert action._states[(1, "g", 1)]["tc"].get("kicked")
    assert not action._app_states[(1, "g", 1)]["lua/foo"].get("kicked")


def test_the_metrics_event_keeps_the_rule_as_text_not_in_the_float_value(monkeypatch):
    """Production 2026-12: `value=rule` ('ai') in the float column of `activity` made every warning and kick fail to be recorded (ValueError in metrics.log)."""
    action._states.clear(); action._kicks.clear(); action._tripped.clear()
    seen = []
    monkeypatch.setattr(action.metrics, "enqueue", lambda sid, kind, **kw: seen.append((kind, kw)))
    now, sent, inst = _kick_world(monkeypatch, 1)
    _drive(now, inst)
    kinds = {k for k, _ in seen}
    assert {"anticheat_warn", "anticheat_kick"} <= kinds, kinds
    for kind, kw in seen:
        assert not isinstance(kw.get("value"), str), (kind, kw)
        assert kw.get("track") == "tc", (kind, kw)
