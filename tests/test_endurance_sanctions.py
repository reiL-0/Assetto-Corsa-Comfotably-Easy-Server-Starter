"""A shared car (driver swap): the sanctions are the car's, whoever of its drivers earned them."""
import json

from app.live.racecontrol import RaceControl
from app.models import Penalty
from app.results import apply_penalties, parse_result_file
from app.stewards.auto import _racing


def _result(tmp_path):
    lap = lambda g, car: {"DriverGuid": g, "CarId": car, "LapTime": 90000, "Cuts": 0}
    row = lambda g, car, t: {"DriverName": g, "DriverGuid": g, "CarId": car, "CarModel": "c", "BestLap": 90000, "TotalTime": t}
    p = tmp_path / "r.json"
    p.write_text(json.dumps({"Type": "Race", "Cars": [{"CarId": 0, "Driver": {"GuidsList": ["a", "b"]}}, {"CarId": 1, "Driver": {"GuidsList": ["x"]}}],
                             "Result": [row("a", 0, 360000), row("x", 1, 361000)],
                             "Laps": [lap("a", 0), lap("x", 1), lap("a", 0), lap("x", 1), lap("b", 0), lap("x", 1), lap("b", 0), lap("x", 1)]}))
    return parse_result_file(p)


def test_penalty_of_the_other_driver_counts_for_the_car_and_laps_are_the_cars(tmp_path):
    parsed = _result(tmp_path)
    assert "b" in _racing(parsed)
    out = apply_penalties(parsed, [Penalty(server_id=1, filename="r", driver_guid="b", kind="time", value=500, created_by="auto")])
    car = out["classification"][0]
    assert (car["driver_guid"], car["laps"], car["time_penalty_ms"]) == ("a", 4, 500)   # still first: 360.5 s with its 4 laps


def test_swap_carries_the_sanctions_to_who_sits_in_the_car():
    rc = RaceControl()
    rc.shared_cars = frozenset({0})
    rc.audit_guids = {0: "a", 1: "x"}
    rc.conduct, rc.flag_count, rc.cuts_totals = {"a": 2, "x": 1}, {("a", "blue"): 1}, {"a": (3, 0)}
    rc.disqualified.add("a")
    rc.audit_guids = {0: None, 1: "x"}   # the car is empty during the swap
    rc.audit_guids = {0: "b", 1: "y"}
    assert rc.conduct == {"b": 2, "x": 1}   # car 1 is not shared: nothing moves to "y"
    assert rc.flag_count == {("b", "blue"): 1} and rc.cuts_totals == {"b": (3, 0)}
    assert rc.disqualified == {"a", "b"}
