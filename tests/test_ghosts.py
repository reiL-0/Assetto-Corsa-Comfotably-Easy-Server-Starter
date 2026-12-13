"""ops/ghosts.py + the positions of the other cars in ops/fake_client.py: a bot sees the cars of other processes (the pace car, a human) where they are and queues behind them."""
import importlib.util
import math
import struct
import sys
from pathlib import Path

import test_pace_bot as t

_spec = importlib.util.spec_from_file_location("race_bot", Path(__file__).resolve().parent.parent / "ops" / "race_bot.py")
rb = importlib.util.module_from_spec(_spec)
sys.modules["race_bot"] = rb
_spec.loader.exec_module(rb)
gh, fc = rb.gh, rb.fc


def lines(tmp_path):
    bot = t.make(tmp_path)
    return bot.fast, bot.pit


def at(line, s, lat):
    x, y, z, yaw = line.at(s)
    return x - lat * math.cos(yaw), y, z + lat * math.sin(yaw)


def test_a_ghost_stands_where_the_car_was_seen_with_its_side_and_speed(tmp_path):
    fast, pit = lines(tmp_path)
    g = gh.Ghost(fast, pit)
    g.see(0.0, *at(fast, 300.0, 1.5))
    g.see(0.1, *at(fast, 302.0, 1.5))   # 2 m in 0.1 s = 72 km/h
    assert g.bot.path == "fast" and abs(g.bot.s - 302.0) < 3.0
    assert abs(g.bot.lateral - 1.5) < 0.4, g.bot.lateral
    assert 55 < g.kmh < 80 and not g.bot.parked


def test_a_car_in_the_pit_lane_is_a_pit_car_and_one_that_does_not_move_is_parked(tmp_path):
    fast, pit = lines(tmp_path)
    g = gh.Ghost(fast, pit)
    g.see(0.0, *at(pit, pit.total / 2, 0.0))
    g.see(0.1, *at(pit, pit.total / 2, 0.0))
    assert g.bot.path == "pit" and g.bot.parked and g.kmh < 1.0


def test_a_bot_queues_behind_a_ghost_it_cannot_see_as_a_bot(tmp_path):
    fast, pit = lines(tmp_path)
    me = rb.RaceBot(t.make(tmp_path), 200.0)
    me.bot.path, me.bot.s, me.bot.top, me.bot.parked = "fast", 100.0, 200.0, False
    g = gh.Ghost(fast, pit)
    for k in range(3):
        g.see(k * 0.1, *at(fast, 160.0 + 1.0 * k, 0.0))   # 60 m ahead at ~36 km/h
    free = me.target([me])
    queued = me.target([me, g])
    assert queued < free and queued < 120, (free, queued)


def test_the_server_relays_the_others_positions_and_the_client_keeps_the_last_per_car():
    d = fc.FakeDriver("127.0.0.1", 1, guid=1, name="x")
    pak = bytes([fc.POSITION_UPDATE, 7]) + bytes(7) + struct.pack("<3f", -914.5, -72.4, 483.4) + bytes(40)
    assert len(pak) == 61

    class Sock:
        n = 0

        def recv(self, _):
            self.n += 1
            if self.n == 1:
                return pak
            d._stop.set()
            raise OSError
    d.udp = Sock()
    d._udp_loop()
    t_, x, y, z = d.others[7]
    assert (round(x, 1), round(y, 1), round(z, 1)) == (-914.5, -72.4, 483.4)


def test_ghosts_of_cars_that_are_ours_or_gone_are_dropped(tmp_path):
    fast, pit = lines(tmp_path)

    class D:
        session_id = 1
        others = {1: (5.0, *at(fast, 10.0, 0.0)), 9: (5.0, *at(fast, 50.0, 0.0))}
    seen = {}
    assert len(gh.update(seen, [D()], fast, pit, 5.5)) == 1 and 9 in seen   # (car 1 is the driver's own)
    assert gh.update(seen, [D()], fast, pit, 5.0 + gh.STALE_S + 1) == []


def _free_pass_car(tmp_path):
    me = rb.RaceBot(t.make(tmp_path), 200.0)
    me.bot.path, me.bot.s, me.bot.top, me.bot.parked = "fast", 100.0, 200.0, False
    me.car_id = 6
    me.state.flag, me.state.pace_lead, me.state.free_pass = "yellow", True, 6
    return me


def test_the_free_pass_car_goes_round_the_pace_car_but_queues_behind_the_cars_of_the_line(tmp_path, monkeypatch):
    monkeypatch.setattr(rb, "PASS_MAX_CURV", 1.0)   # (the toy circle is a bend all the way round)
    fast, pit = lines(tmp_path)
    g = gh.Ghost(fast, pit)   # the pace car: seen from outside, a ghost
    g.cid = 9
    for k in range(3):
        g.see(k * 0.1, *at(fast, 140.0 + 1.0 * k, 0.0))
    me = _free_pass_car(tmp_path)
    me.state.pace_car_id = 9
    for _ in range(30):
        me.decide_pass([me, g])
    assert me.bot.lateral_goal != 0.0, "it must go out round the pace car"
    slow = rb.RaceBot(t.make(tmp_path), 120.0)   # a car of the line, another bot
    slow.bot.path, slow.bot.s, slow.bot.top, slow.bot.parked = "fast", 140.0, 40.0, False
    me = _free_pass_car(tmp_path)
    me.state.pace_car_id = 9
    for _ in range(30):
        me.decide_pass([me, slow])
    assert me.bot.lateral_goal == 0.0, "it must not pass the cars of the line"
    human = gh.Ghost(fast, pit)   # a driver of the line that is not the pace car: it is not passed either
    human.cid = 7
    for k in range(3):
        human.see(k * 0.1, *at(fast, 140.0 + 1.0 * k, 0.0))
    me = _free_pass_car(tmp_path)
    me.state.pace_car_id = 9
    for _ in range(30):
        me.decide_pass([me, human])
    assert me.bot.lateral_goal == 0.0, "nor a human of the line"
    me.state.free_pass = None   # no free pass: nobody passes under the yellow either
    me.decide_pass([me, g])
    assert me.bot.lateral_goal == 0.0


def test_a_burst_of_packets_or_a_jump_is_not_a_speed(tmp_path):
    fast, pit = lines(tmp_path)
    g = gh.Ghost(fast, pit)
    g.see(0.0, *at(fast, 300.0, 0.0))
    g.see(0.1, *at(fast, 303.0, 0.0))   # 30 m/s = 108 km/h: the first speed is taken as it is
    assert abs(g.kmh - 108.0) < 2.0, g.kmh
    g.see(0.1001, *at(fast, 303.5, 0.0))   # 0.1 ms later: a burst, no speed
    assert abs(g.kmh - 108.0) < 2.0, g.kmh
    g.see(0.2, *at(fast, 100.0, 0.0))   # a jump (back to the pits): not a speed either
    assert abs(g.kmh - 108.0) < 2.0, g.kmh


def test_one_driver_that_hears_nothing_does_not_blind_the_field_and_a_gone_car_is_not_made_again(tmp_path):
    fast, pit = lines(tmp_path)
    deaf, hears = fc.FakeDriver("x", 1, guid=1, name="a"), fc.FakeDriver("x", 1, guid=2, name="b")
    deaf.session_id, hears.session_id = 1, 2
    hears.others[9] = (100.0, *at(fast, 200.0, 0.0))
    hears.others[8] = (90.0, *at(fast, 250.0, 0.0))   # last heard 10 s ago
    seen = {}
    live = gh.update(seen, [deaf, hears], fast, pit, 100.5)
    assert [g.cid for g in live] == [9] and list(seen) == [9], "the first driver hears nothing; the second hears the pace car; the one not heard for 10 s is not made"
