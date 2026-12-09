"""A number is one car's on a league's roster: "07" and "7" are the same; the owner may save it again; a car that does not race holds none; the refusal is not the archived one."""
from test_session import V, api

A, B, C = "76561198000000081", "76561198000000082", "76561198000000083"


def test_number_unique_per_league():
    lid = api.post(f"{V}/championships", json={"name": "Liga num"}).json()["id"]
    other = api.post(f"{V}/championships", json={"name": "Liga num 2"}).json()["id"]
    url = f"{V}/championships/{lid}/members"
    assert api.post(url, json={"guid": A, "name": "A", "number": "7"}).status_code == 200
    assert api.post(url, json={"guid": A, "name": "A2", "number": "7"}).status_code == 200, "its owner saves it again"
    for n in ("7", "07", "007"):
        r = api.post(url, json={"guid": B, "name": "B", "number": n})
        assert r.status_code == 409 and "number taken" in r.json()["detail"], (n, r.text)
    assert api.post(url, json={"guid": B, "name": "B", "number": "8"}).status_code == 200
    assert api.post(url, json={"guid": B, "name": "B"}).json()["number"] == "8", "not named: kept"
    assert api.post(url, json={"guid": C, "name": "C", "number": ""}).status_code == 200 and api.post(url, json={"guid": B, "name": "B", "number": ""}).status_code == 200, "no number is no number"
    assert api.post(f"{V}/championships/{other}/members", json={"guid": B, "name": "B", "number": "7"}).status_code == 200, "another league, another board"
    assert api.post(url, json={"guid": C, "name": "Pace", "number": "7", "non_racing": True}).status_code == 200, "a car that does not race"
    assert api.post(url, json={"guid": B, "name": "B", "number": "7"}).status_code == 409, "...and it holds nothing back"
