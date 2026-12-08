"""Content Manager's «wait for the car» for the driver swap of a shared car (app/wake.py swap_view)."""
from types import SimpleNamespace

from app import wake

ENTRIES = [{"MODEL": "a", "GUID": "11;12"}, {"MODEL": "a", "GUID": "13"}, {"MODEL": "b", "GUID": ""}]
BODY = {"Cars": [{"Model": m, "IsConnected": c, "IsRequestedGUID": r, "IsEntryList": True} for m, c, r in (("a", False, True), ("a", False, False), ("b", False, False))], "Features": ["x"]}


def srv(entries=ENTRIES, pickup=1):
    return SimpleNamespace(entry_list=entries, config={"SERVER": {"PICKUP_MODE_ENABLED": pickup}})


def test_a_team_driver_sees_only_his_car_and_not_booked():
    out = wake.swap_view(srv(), "12", BODY)
    assert [(c["IsEntryList"], c["IsRequestedGUID"]) for c in out["Cars"]] == [(True, False), (False, False), (False, False)]
    assert out["Features"] == ["x"] and BODY["Cars"][0]["IsRequestedGUID"] and BODY["Cars"][1]["IsEntryList"]   # (the cached answer is not touched)


def test_everyone_else_gets_the_answer_as_it_was():
    s = srv()
    for guid in ("13", "99", "", "1"):
        assert wake.swap_view(s, guid, BODY) is BODY
    assert wake.swap_view(srv(ENTRIES[:2]), "11", BODY) is BODY   # another list than acServer's
    assert wake.swap_view(srv([{"MODEL": "z", "GUID": "11;12"}] + ENTRIES[1:]), "11", BODY) is BODY
    assert wake.swap_view(srv(pickup=0), "11", BODY) is BODY   # (booking mode: unbooked would disable Join)
