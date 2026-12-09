"""A roster write that does not name `exempt` / `non_racing` keeps what was saved (the Grid roster feed sends only name and team); naming them still changes them."""
from test_session import V, api

G = "76561198000000077"


def _lg():
    return api.post(f"{V}/championships", json={"name": "Liga keep"}).json()["id"]


def test_omitted_flags_are_kept_and_named_ones_still_apply():
    lid = _lg()
    url = f"{V}/championships/{lid}/members"
    r = api.post(url, json={"guid": G, "name": "Uno", "exempt": True, "non_racing": True})
    assert r.status_code == 200 and r.json()["exempt"] and r.json()["non_racing"]
    r = api.post(url, json={"guid": G, "name": "Uno G", "team": "Eq"})   # what the feed sends
    assert r.status_code == 200 and (r.json()["name"], r.json()["team"]) == ("Uno G", "Eq")
    assert r.json()["exempt"] is True and r.json()["non_racing"] is True, "the flags were wiped"
    r = api.post(url, json={"guid": G, "name": "Uno G", "exempt": False})
    assert r.json()["exempt"] is False and r.json()["non_racing"] is True
    r = api.post(url, json={"guid": "76561198000000078", "name": "Nuevo"})
    assert r.json()["exempt"] is False and r.json()["non_racing"] is False


def test_omitted_team_and_car_are_kept_too():
    lid = _lg()
    url = f"{V}/championships/{lid}/members"
    api.post(url, json={"guid": G, "name": "Uno", "team": "Eq", "car": "bmw"})
    r = api.post(url, json={"guid": G, "name": "Uno G"}).json()
    assert (r["name"], r["team"], r["car"]) == ("Uno G", "Eq", "bmw")
    r = api.post(url, json={"guid": G, "name": "Uno G", "team": "", "car": ""}).json()
    assert (r["team"], r["car"]) == ("", ""), "named and empty still clears"
