"""docs/endurance-lap-credit.md: the lap a driver swap loses. One test per scenario of its table (the number is in the name)."""
import json
import struct

import pytest

from app import gridtimes, lapcredit
from app.results import apply_penalties, parse_result_file

BOX = (10.0, 0.0, 5.0)   # a pit box just before the line (spline 0.95)


class Race:
    def __init__(self, laps=5):
        self.count, self.t = {0: (laps, 450000), 1: (laps, 451000)}, 0.0
        self.tr = lapcredit.Tracker(lambda c: self.count[c])
        self.credited = []

    def at(self, spline, pos=(100.0, 0.0, 100.0), kmh=150.0, car=0):
        self.t += 1
        self.tr.update(car, spline, pos, kmh, self.t)
        self.credited += [c for c, p, _ in self.tr.due(self.t) if self.count[c][0] == p["count"]]   # (the same check `write` makes)

    def drive(self, a, b, car=0):
        steps = max(1, int(round((b - a) / 0.05)))
        for i in range(steps + 1):
            self.at((a + (b - a) * i / steps) % 1.0, car=car)

    def lap_to_box(self, spline=0.95, car=0, pos=BOX):
        self.drive(0.98, 1.02, car)
        self.drive(0.02, 0.92, car)
        self.at(spline, pos, 0.0, car)

    def get_in(self, pos=BOX, spline=0.95, car=0):
        self.tr.joined(car, self.t)
        self.at(spline, pos, 0.0, car)

    def out(self, car=0):
        self.drive(0.96, 1.06, car)
        for _ in range(8):
            self.at(0.07, car=car)

    def swap(self, car=0):
        self.tr.left(car)
        self.get_in(car=car)
        self.out(car)


def test_01_box_before_the_line_is_credited_once():
    r = Race(); r.lap_to_box(); r.swap()
    assert r.credited == [0]


def test_02_box_after_the_line():
    r = Race(); r.drive(0.1, 1.03); r.at(0.04, BOX, 0.0); r.tr.left(0); r.get_in(BOX, 0.04); r.drive(0.04, 0.5)
    assert not r.credited and r.tr.car(0).pending is None


def test_03_a_stop_without_leaving():
    r = Race(); r.lap_to_box(); r.out()
    assert not r.credited


def test_04_05_left_on_the_track_and_the_next_one_appears_in_the_box():
    r = Race(); r.drive(0.1, 0.8); r.at(0.8, (500.0, 0.0, 500.0), 0.0); r.tr.left(0); r.get_in(); r.out()
    assert not r.credited


@pytest.mark.parametrize("from_spline", [0.4, 0.75])
def test_06_07_back_to_the_pits_mid_lap(from_spline):
    r = Race(); r.drive(0.98, 1.02); r.drive(0.02, from_spline); r.at(0.95, BOX, 0.0); r.swap()
    assert not r.credited


def test_08_left_while_rolling():
    r = Race(); r.drive(0.98, 1.02); r.drive(0.02, 0.95); r.swap()
    assert not r.credited


def test_10_two_drivers_get_in_before_the_line_one_lap():
    r = Race(); r.lap_to_box(); r.tr.left(0); r.get_in(); r.tr.left(0); r.get_in(); r.out()
    assert r.credited == [0]


def test_11_the_game_sends_the_lap():
    r = Race(); r.lap_to_box(); r.tr.left(0); r.get_in(); r.drive(0.96, 1.02); r.tr.lap(0, r.t); r.out()
    assert not r.credited
    r = Race(); r.lap_to_box(); r.tr.left(0); r.get_in(); r.count[0] = (6, 540000); r.out()   # (the packet was lost: acServer's counter says it)
    assert not r.credited


def test_12_a_line_that_flickers():
    r = Race(); r.lap_to_box(); r.tr.left(0); r.get_in()
    for s in (0.98, 0.01, 0.99, 0.02, 0.99, 0.03):
        r.at(s)
    r.out()
    assert r.credited == [0]


def test_18_first_lap():
    r = Race(laps=0); r.lap_to_box(); r.swap()
    assert r.credited == [0]


def test_19_lost_packets_and_25_a_bit_of_reverse():
    r = Race(); r.drive(0.98, 1.02); r.drive(0.02, 0.5); r.at(0.58); r.drive(0.58, 0.93); r.at(0.91); r.at(0.95, BOX, 0.0); r.swap()
    assert r.credited == [0]


def test_24_two_cars_at_once():
    r = Race(); r.lap_to_box(); r.lap_to_box(car=1, pos=(20.0, 0.0, 5.0)); r.tr.left(0); r.tr.left(1)
    r.get_in(); r.get_in((20.0, 0.0, 5.0), car=1); r.out(); r.out(1)
    assert r.credited == [0, 1]


class FakeMem:
    def __init__(self, laps=5, finished=False, index=2):
        self.b = {}
        self.put(gridtimes.CURRENT_INDEX, struct.pack("<i", index))
        self.put(gridtimes.CARS, struct.pack("<III", 0x1000, 2, 2))
        self.put(0x1000, struct.pack("<II", 0x2000, 0x3000))
        for i, base in enumerate((0x2000, 0x3000)):
            self.put(base + gridtimes.CAR_SESSION_ID, bytes([i]))
        for off, at, vals in ((lapcredit.LAP_COUNTER, 0x4000, (laps, laps)), (lapcredit.TOTAL_TIME, 0x5000, (450000, 451000))):
            self.put(gridtimes.CURRENT_RESULT + off, struct.pack("<III", at, 2, 2))
            self.put(at, struct.pack("<II", *vals))
        self.put(lapcredit.LEADER_LAPS, struct.pack("<I", laps))
        self.put(lapcredit.LEADER_FINISHED, bytes([finished]))

    def put(self, addr, data):
        for i, v in enumerate(data):
            self.b[addr + i] = v

    write = put

    def read(self, addr, n):
        return bytes(self.b[addr + i] for i in range(n))


def test_the_write_puts_the_lap_the_time_and_the_leader():
    m = FakeMem()
    assert lapcredit.write(m, 0, 2, 5, 90000, 0) == 540000
    assert lapcredit.counters(m, 0) == (6, 540000) and lapcredit.counters(m, 1) == (5, 451000)
    assert struct.unpack("<I", m.read(lapcredit.LEADER_LAPS, 4))[0] == 6


@pytest.mark.parametrize("mem,index,expected,race_laps", [
    (FakeMem(finished=True), 2, 5, 0),   # 16
    (FakeMem(), 2, 5, 6),                # 17
    (FakeMem(), 3, 5, 0),                # 22
    (FakeMem(), 2, 4, 0),                # 11
])
def test_16_17_22_nothing_is_written(mem, index, expected, race_laps):
    before = dict(mem.b)
    with pytest.raises(gridtimes.GridError):
        lapcredit.write(mem, 0, index, expected, 90000, race_laps)
    assert mem.b == before


def test_23_the_result_counts_the_credited_lap(tmp_path):
    lap = lambda g, car, ts: {"DriverGuid": g, "CarId": car, "LapTime": 90000, "Timestamp": ts, "Cuts": 0}
    p = tmp_path / "x_RACE.json"
    p.write_text(json.dumps({"Type": "RACE", "Result": [{"DriverName": g, "DriverGuid": g, "CarId": i, "CarModel": "c", "BestLap": 90000, "TotalTime": 270000 + i} for i, g in enumerate("ab")],
                             "Laps": [lap("a", 0, 90000), lap("b", 1, 90001), lap("a", 0, 270000), lap("b", 1, 180001), lap("b", 1, 270001)]}))
    p.with_suffix(".lapcredit").write_text(json.dumps([{"car_id": 0, "guid": "a", "name": "a", "ms": 90000, "at": 180000}]))
    parsed = parse_result_file(p)
    assert sum(x["driver_guid"] == "a" for x in parsed["laps"]) == 3
    from app.models import Penalty
    out = apply_penalties(parsed, [Penalty(server_id=1, filename=p.name, driver_guid="a", kind="time", value=0, created_by="auto")])
    assert [e["laps"] for e in out["classification"]] == [3, 3]


def test_09_13_14_15_what_the_client_feeds(monkeypatch):
    """The gate before the tracker: only a race, only shared cars, a new session forgets; and any car's packet ticks the wait of a car that is gone again."""
    from types import SimpleNamespace
    given = []
    monkeypatch.setattr(lapcredit, "_credit", lambda client, sid, p, at: given.append(sid))
    client = SimpleNamespace(session={"session_type": 1}, board=SimpleNamespace(shared={0}), lap_tracker=None, lap_credits=[])
    move = lambda car: lapcredit.on_event(client, {"type": "car_update", "car_id": car, "spline_pos": 0.5, "pos": (0, 0, 0), "velocity": (0, 0, 0)})
    move(0)
    assert client.lap_tracker is None   # 14: practice
    client.session = {"session_type": 3}
    move(1)
    assert client.lap_tracker is None   # 15: a car of one driver
    move(0)
    car = client.lap_tracker.car(0)
    car.pending, car.crossed = {"count": 1}, 0.0
    lapcredit.on_event(client, {"type": "connection_closed", "car_id": 0})
    move(1)
    assert given == [0]
    lapcredit.on_event(client, {"type": "new_session"})
    assert client.lap_tracker is None   # 13
