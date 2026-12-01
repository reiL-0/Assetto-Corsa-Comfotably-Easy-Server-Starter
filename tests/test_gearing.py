"""Gearing seen on the wire (app/live/gearing.py) and how /admin/setup gets it (app/setupcheck.listing)."""

from app import setupcheck
from app.live.gearing import Gearing, MIN_SAMPLES

BASE = {3: 9.0, 4: 12.0, 5: 15.0}   # raw gear (3 = 2nd) -> speed (m/s) per 1000 rpm of a stock car


def drive(g, slot, guid, ratios, laps=2, now=1000.0, brake_every=0):
    """A car accelerating gently through 2nd-4th: one packet every 0.2 s, its rpm from its own ratios."""
    t, n = now, 0
    for _ in range(laps):
        for gear, ratio in ratios.items():
            speed = ratio * 3.5   # (about 3500 rpm at the start of the gear)
            for _ in range(MIN_SAMPLES + 10):
                n += 1
                blip = 1.0
                if brake_every and n % brake_every == 0:
                    speed -= 3.0   # a braking packet, with a throttle blip (its rpm says nothing of the gearing): dropped
                    blip = 1.4
                else:
                    speed += 0.2
                g.observe(slot, guid, gear, int(speed * 1000 / ratio * blip), [speed, 0.5, 0.0], now=t)
                t += 0.2
    return t


def cars(*slots, model="gt3"):
    return {s: {"driver_guid": f"7656119000000000{s}", "car_model": model} for s in slots}


def test_same_gearing_is_ok_and_a_different_gear_is_odd():
    g = Gearing()
    for s in (1, 2, 3):
        drive(g, s, f"7656119000000000{s}", BASE)
    drive(g, 4, "76561190000000004", {**BASE, 4: 12.0 * 1.05})   # 3rd gear 5 % longer
    v = g.verdicts(cars(1, 2, 3, 4), now=1100.0)
    assert [v[s]["status"] for s in (1, 2, 3)] == ["ok"] * 3, v
    assert v[4]["status"] == "odd" and {x["gear"]: x["dev_pct"] for x in v[4]["gears"]}[3] > 4, v[4]


def test_a_final_drive_a_little_off_in_every_gear_is_odd():
    g = Gearing()
    for s in (1, 2, 3):
        drive(g, s, f"7656119000000000{s}", BASE)
    drive(g, 4, "76561190000000004", {k: r * 1.02 for k, r in BASE.items()})   # +2 % in 2nd, 3rd and 4th: below the 3 % of one gear, the same way in three
    assert g.verdicts(cars(1, 2, 3, 4), now=1100.0)[4]["status"] == "odd"


def test_no_reference_is_learning():
    g = Gearing()
    drive(g, 1, "76561190000000001", BASE)
    drive(g, 2, "76561190000000002", {**BASE, 4: 12.0 * 1.05})
    v = g.verdicts(cars(1, 2), now=1100.0)
    assert v[1]["status"] == v[2]["status"] == "learning", "one other car is no reference"
    drive(g, 3, "76561190000000003", {k: r * 1.10 for k, r in BASE.items()})   # (the two others of car 1 now disagree among themselves)
    assert g.verdicts(cars(1, 2, 3), now=1100.0)[1]["status"] == "learning"
    v = g.verdicts({**cars(1, 2), 3: {"driver_guid": "76561190000000003", "car_model": "other"}}, now=1100.0)
    assert v[1]["status"] == "learning", "another model is no reference"


def test_the_route_compares_nobody_when_the_entry_list_cannot_be_read(monkeypatch):
    from app import racecontrol
    seen = {}
    monkeypatch.setattr(setupcheck, "fixed_for", lambda sid, slot: (None, None, "entry_list.ini unreadable"))

    class FakeGearing:
        def verdicts(self, cars):
            seen.update(cars)
            return {}

    class Acsp:
        cars = {1: {"driver_guid": "76561190000000001", "car_model": "gt3"}, 2: {"driver_guid": "76561190000000002", "car_model": "gt3"}}
        gearing = FakeGearing()
        from app.live.shadow import Shadow
        shadow = Shadow()

    class Inst:
        acsp = Acsp()

    monkeypatch.setattr(racecontrol, "_get", lambda sess, sid: None)
    monkeypatch.setattr(racecontrol, "_live", lambda sid: Inst())
    racecontrol.setup_reports(7, None)
    assert seen[1]["setup"] != seen[2]["setup"], "two cars whose setup is unknown are not each other's reference"


def test_cars_on_another_fixed_setup_are_no_reference():
    g = Gearing()
    drive(g, 1, "76561190000000001", BASE)
    for s in (2, 3):
        drive(g, s, f"7656119000000000{s}", {k: r * 1.05 for k, r in BASE.items()})   # two cars on another (legal) setup, agreeing among themselves
    group = {1: {"driver_guid": "76561190000000001", "car_model": "gt3", "setup": "a.ini"},
             2: {"driver_guid": "76561190000000002", "car_model": "gt3", "setup": "b.ini"}, 3: {"driver_guid": "76561190000000003", "car_model": "gt3", "setup": "b.ini"}}
    assert g.verdicts(group, now=1100.0)[1]["status"] == "learning", "the right car is not judged against another setup"


def test_braking_packets_and_old_samples_do_not_count_and_a_new_driver_starts_clean():
    g = Gearing()
    for s in (1, 2, 3):
        drive(g, s, f"7656119000000000{s}", BASE, brake_every=4)
    assert all(v["status"] == "ok" for v in g.verdicts(cars(1, 2, 3), now=1100.0).values()), "braking packets are dropped, the rest still agree"
    assert all(v["status"] == "learning" for v in g.verdicts(cars(1, 2, 3), now=1000.0 + 3600).values()), "samples older than MAX_AGE do not count"
    g.observe(1, "76561190000000099", 4, 4000, [30.0, 0.0, 0.0], now=1101.0)   # another driver in slot 1
    v = g.verdicts({**cars(2, 3), 1: {"driver_guid": "76561190000000099", "car_model": "gt3"}}, now=1101.0)
    assert v[1]["status"] == "learning" and v[1]["gears"] == [], "the previous driver's samples are gone"
    g.drop(2)
    assert 2 not in g.verdicts(cars(2, 3), now=1101.0)


def test_the_listing_flags_a_signed_ok_that_the_wire_contradicts(monkeypatch):
    monkeypatch.setattr(setupcheck, "fixed_for", lambda sid, slot: ("gt3-fixed.ini", {"A": 1}, None) if slot == 1 else (None, None, None))
    guid1, guid2 = "76561190000000001", "76561190000000002"
    setupcheck._reports.clear()
    setupcheck.publish(99, 1, guid1, "Ana", "gt3-fixed.ini", {"status": "ok", "diffs": [], "cockpit": [], "missing": [], "compared": 1}, False, "legal", None, {"A": 1}, lambda: guid1)
    odd = {"status": "odd", "gears": [{"gear": 3, "dev_pct": 5.0, "n": 30}], "compared_with": 3}
    rows = {r["car_id"]: r for r in setupcheck.listing(99, {1: {"driver_guid": guid1, "driver_name": "Ana"}, 2: {"driver_guid": guid2, "driver_name": "Beto"}, 3: {"driver_guid": "76561190000000003"}},
                                                        {1: {**odd, "guid": guid1}, 2: {**odd, "guid": guid2}, 3: {"status": "ok", "gears": [], "guid": "76561190000000003"}})}
    assert rows[1]["status"] == "ok" and rows[1]["contradiction"] and rows[1]["gearing"]["status"] == "odd", "the setup's status stays; the contradiction is its own flag"
    assert rows[2]["status"] == "free" and rows[2]["gearing"]["status"] == "odd" and not rows[2]["contradiction"], "no fixed setup: listed for its gearing, information only"
    assert 3 not in rows, "a free car with normal gearing and no report is not listed"
    setupcheck.publish(99, 1, guid1, "Ana", "gt3-fixed.ini", {"status": "incomplete", "diffs": [], "cockpit": [], "missing": ["FINAL_RATIO"], "compared": 1}, False, "legal", None, {"A": 1}, lambda: guid1)
    rows = {r["car_id"]: r for r in setupcheck.listing(99, {1: {"driver_guid": guid1, "driver_name": "Ana"}}, {1: {**odd, "guid": guid1}})}
    assert not rows[1]["contradiction"], "an incomplete report may lack exactly the gear items: no contradiction claimed"
    setupcheck._reports.clear()
