import json
import secrets
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import ADMIN
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.auth import _sha
from app.config import settings
from app.db import engine
from app.main import app
from app.models import ChampionshipEvent, Penalty, Token, User
from app.results import apply_penalties, parse_result_file

V = "/api/v1"
api = TestClient(app, headers=ADMIN)
A, B, C, D = "76561190000000001", "76561190000000002", "76561190000000003", "76561190000000004"


def _result(sid: int, name: str, kind: str = "Race") -> Path:
    """A 4-driver result: A, B, C finish 5 laps, D is a lap down. B is 5 s behind A, C 10 s."""
    rows = [("A", A, 600000), ("B", B, 605000), ("C", C, 610000), ("D", D, 590000)]
    laps = [{"DriverName": n, "DriverGuid": g, "CarId": i, "LapTime": 120000, "Cuts": 0}
            for i, (n, g, _) in enumerate(rows) for _ in range(4 if n == "D" else 5)]
    d = Path(settings.data_dir) / "instances" / str(sid) / "results"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(json.dumps({
        "Type": kind, "TrackName": "spa", "Name": kind,
        "Result": [{"DriverName": n, "DriverGuid": g, "CarModel": "bmw", "BestLap": 119000 + i, "TotalTime": t}
                   for i, (n, g, t) in enumerate(rows)],
        "Laps": laps}))
    return d / name


def P(guid, kind, value=0):
    return Penalty(server_id=1, filename="x", driver_guid=guid, kind=kind, value=value, reason="test")


def _order(parsed):
    return [e["driver_name"] for e in parsed["classification"]]


def test_apply_penalties_reorders_and_keeps_the_original_visible(tmp_path):
    f = _result(api.post(f"{V}/servers", json={"name": "t"}).json()["id"], "pure.json")
    base = parse_result_file(f)
    plain = apply_penalties(base, [])
    assert _order(plain) == ["A", "B", "C", "D"] and plain["classification"][1]["gap_ms"] == 5000
    # +20 s on the winner: B and C pass him
    timed = apply_penalties(base, [P(A, "time", 20000)])
    assert _order(timed) == ["B", "C", "A", "D"] and [e["position"] for e in timed["classification"]] == [1, 2, 3, 4]
    a = timed["classification"][2]
    assert a["original_position"] == 1 and a["time_penalty_ms"] == 20000 and a["adjusted_total_ms"] == 620000
    assert timed["classification"][0]["gap_ms"] is None and timed["classification"][1]["gap_ms"] == 5000
    # laps come first: a huge time penalty on C does not drop him below D, who is a lap down
    assert _order(apply_penalties(base, [P(C, "time", 600000)])) == ["A", "B", "C", "D"]
    # places lost
    assert _order(apply_penalties(base, [P(B, "position", 2)])) == ["A", "C", "D", "B"]
    assert _order(apply_penalties(base, [P(D, "position", 5)])) == ["A", "B", "C", "D"]  # cannot fall off the end
    # disqualification
    dsq = apply_penalties(base, [P(A, "dsq")])
    assert _order(dsq) == ["B", "C", "D", "A"] and dsq["classification"][3]["position"] is None
    assert dsq["classification"][0]["position"] == 1 and dsq["classification"][3]["disqualified"] is True
    # grid / points do not touch the classification
    g = apply_penalties(base, [P(A, "grid", 2), P(B, "points", 10)])
    assert _order(g) == ["A", "B", "C", "D"] and g["grid"] == [B, C, A, D]
    assert g["classification"][1]["points_penalty"] == 10
    # a result with no penalties and the raw parser agree on order
    assert [e["driver_guid"] for e in plain["classification"]] == [e["driver_guid"] for e in base["classification"]]


def test_qualifying_is_not_resorted_by_race_time(tmp_path):
    f = _result(api.post(f"{V}/servers", json={"name": "t"}).json()["id"], "quali.json", "Qualify")
    out = apply_penalties(parse_result_file(f), [P(A, "time", 20000)])
    assert _order(out) == ["A", "B", "C", "D"]  # a time penalty is a race notion
    assert _order(apply_penalties(parse_result_file(f), [P(A, "position", 1)])) == ["B", "A", "C", "D"]


def _sid_and_file(name="api.json"):
    sid = api.post(f"{V}/servers", json={"name": "t"}).json()["id"]
    _result(sid, name)
    return sid, name


def _client(role):
    raw = secrets.token_urlsafe(16)
    with Session(engine) as s:
        u = User(username=f"{role}-{raw[:5]}", role=role)
        s.add(u)
        s.commit()
        s.add(Token(user_id=u.id, token_hash=_sha(raw), name="t", created_at=datetime.now(UTC)))
        s.commit()
    return TestClient(app, headers={"Authorization": f"Bearer {raw}"})


def test_penalty_api_roundtrip_and_parsed_result():
    sid, name = _sid_and_file()
    url = f"{V}/servers/{sid}/results/{name}/penalties"
    steward = _client("steward")
    r = steward.post(url, json={"driver_guid": A, "kind": "time", "value": 20, "reason": "Contacto con B en la curva 3"})
    assert r.status_code == 201 and r.json()["value"] == 20 and r.json()["created_by"].startswith("steward-")
    pid = r.json()["id"]
    assert [p["id"] for p in api.get(url).json()] == [pid]
    parsed = api.get(f"{V}/servers/{sid}/results/{name}/parsed").json()
    assert [e["driver_name"] for e in parsed["classification"]][:3] == ["B", "C", "A"]
    assert parsed["classification"][2]["penalties"][0]["reason"].startswith("Contacto")
    raw = api.get(f"{V}/servers/{sid}/results/{name}/parsed", params={"raw": True}).json()
    assert [e["driver_name"] for e in raw["classification"]] == ["A", "B", "C", "D"]  # exactly what acServer wrote
    assert steward.delete(f"{url}/{pid}").status_code == 204
    assert api.get(f"{V}/servers/{sid}/results/{name}/parsed").json()["classification"][0]["driver_name"] == "A"
    assert steward.delete(f"{url}/{pid}").status_code == 404


def test_penalty_api_validation_and_permissions():
    sid, name = _sid_and_file("val.json")
    url = f"{V}/servers/{sid}/results/{name}/penalties"
    ok = {"driver_guid": A, "kind": "position", "value": 2, "reason": "Salida en falso"}
    assert api.post(url, json={**ok, "driver_guid": "76561190000000099"}).status_code == 400  # not in this result
    for bad in ({"value": 0}, {"value": 31}, {"kind": "time", "value": 0}, {"kind": "time", "value": 3601},
                {"kind": "points", "value": 101}, {"kind": "dsq", "value": 1}):
        assert api.post(url, json={**ok, **bad}).status_code == 422, bad
    for bad in ({"reason": "no"}, {"reason": ""}, {"kind": "fine"}, {"driver_guid": "abc"}):
        assert api.post(url, json={**ok, **bad}).status_code == 422, bad
    assert api.post(url, json={"driver_guid": A, "kind": "dsq", "reason": "Pits abiertos"}).status_code == 201
    assert api.post(f"{V}/servers/{sid}/results/nope.json/penalties", json=ok).status_code == 404
    assert _client("driver").post(url, json=ok).status_code == 403
    assert _client("driver").get(url).status_code == 403
    assert TestClient(app).get(url).status_code == 401


def test_championship_uses_the_penalised_classification():
    sid, name = _sid_and_file("champ.json")
    url = f"{V}/servers/{sid}/results/{name}/penalties"
    cid = api.post(f"{V}/championships", json={"name": "Penalizada"}).json()["id"]
    api.post(f"{V}/championships/{cid}/events", json={"server_id": sid, "filename": name})
    pts = lambda: {r["driver_guid"]: r for r in api.get(f"{V}/championships/{cid}/standings").json()}
    assert pts()[A]["points"] == 25 and pts()[B]["points"] == 18
    api.post(url, json={"driver_guid": A, "kind": "time", "value": 20, "reason": "Contacto"})
    assert (pts()[B]["points"], pts()[C]["points"], pts()[A]["points"]) == (25, 18, 15)  # A drops to 3rd
    api.post(url, json={"driver_guid": B, "kind": "points", "value": 7, "reason": "Conducta antideportiva"})
    assert pts()[B]["points"] == 18 and pts()[B]["penalty_points"] == 7
    api.post(url, json={"driver_guid": C, "kind": "dsq", "reason": "Pits abiertos"})
    assert pts()[C]["points"] == 0  # disqualified drivers score nothing
    assert pts()[A]["points"] == 18  # A moved up to 2nd


def test_penalties_and_their_withdrawal_are_announced(monkeypatch):
    from app import discord
    said = []
    monkeypatch.setattr(discord, "announce", said.append)
    sid, name = _sid_and_file("announce.json")
    url = f"{V}/servers/{sid}/results/{name}/penalties"
    pid = api.post(url, json={"driver_guid": A, "kind": "time", "value": 20, "reason": "Contacto con B"}).json()["id"]
    assert len(said) == 1 and "**A**: +20 s" in said[0] and "Contacto con B" in said[0] and "Carrera" in said[0], said
    api.delete(f"{url}/{pid}")
    assert len(said) == 2 and said[1].startswith("↩️ Sanción retirada a **A** (+20 s)"), said
    api.post(url, json={"driver_guid": A, "kind": "dsq", "reason": "Pits abiertos"})
    api.post(url, json={"driver_guid": B, "kind": "position", "value": 1, "reason": "Salida en falso"})
    assert "descalificado" in said[2] and "pierde 1 posición\n" in said[3] + "\n"
    assert api.post(url, json={"driver_guid": A, "kind": "time", "value": 0, "reason": "mal"}).status_code == 422 and len(said) == 4  # a refused one says nothing



def test_league_catalogue_penalties_are_race_time():
    sid, name = _sid_and_file("liga.json")
    url = f"{V}/servers/{sid}/results/{name}/penalties"
    assert api.get(url + "/catalogue").json() == []   # not a league's result
    cid = api.post(f"{V}/championships", json={"name": "Con catálogo", "penalties": [{"name": "Contacto", "seconds": 5}, {"name": "Grave", "dsq": True}]}).json()["id"]
    api.post(f"{V}/championships/{cid}/events", json={"server_id": sid, "filename": name})
    assert [i["name"] for i in api.get(url + "/catalogue").json()] == ["Contacto", "Grave"]
    r = api.post(url, json={"driver_guid": A, "item": "Contacto", "reason": "con B en la curva 3"}).json()
    assert (r["kind"], r["value"], r["reason"]) == ("time", 5, "Contacto: con B en la curva 3")
    assert api.post(url, json={"driver_guid": B, "item": "Grave"}).json()["kind"] == "dsq"
    assert api.post(url, json={"driver_guid": C, "item": "Inventada"}).status_code == 422
    assert api.post(url, json={"driver_guid": C, "kind": "points", "value": 3, "reason": "Conducta"}).status_code == 422   # no points in a league with a catalogue
    assert api.post(url, json={"driver_guid": C, "kind": "time", "value": 3, "reason": "Atajo"}).status_code == 201


def test_a_driver_with_no_finish_time_does_not_jump_to_the_front_when_a_time_penalty_resorts_the_race():
    """B has the same laps as A and C but never crossed the line (TotalTime 0). With a time penalty the race is re-sorted by laps then time; a zero time must
    not read as «the fastest»: B stays behind everybody who finished, and keeps the order acServer gave among those without a time."""
    sid = api.post(f"{V}/servers", json={"name": "dnf"}).json()["id"]
    rows = [("A", A, 600000), ("B", B, 0), ("C", C, 610000), ("D", D, 0)]
    laps = [{"DriverName": n, "DriverGuid": g, "CarId": i, "LapTime": 120000, "Cuts": 0} for i, (n, g, _) in enumerate(rows) for _ in range(5)]
    d = Path(settings.data_dir) / "instances" / str(sid) / "results"
    d.mkdir(parents=True, exist_ok=True)
    (d / "dnf.json").write_text(json.dumps({
        "Type": "Race", "TrackName": "spa", "Name": "Race",
        "Result": [{"DriverName": n, "DriverGuid": g, "CarModel": "bmw", "BestLap": 119000 + i, "TotalTime": t} for i, (n, g, t) in enumerate(rows)], "Laps": laps}))
    got = apply_penalties(parse_result_file(d / "dnf.json"), [P(A, "time", 20000)])     # A: 620 s, C: 610 s
    assert _order(got) == ["C", "A", "B", "D"], _order(got)


def test_public_races_show_the_penalised_classification_before_and_after_archiving():
    sid, name = _sid_and_file("pub.json")
    cid = api.post(f"{V}/championships", json={"name": "Publica"}).json()["id"]
    api.post(f"{V}/championships/{cid}/events", json={"server_id": sid, "filename": name})
    api.post(f"{V}/servers/{sid}/results/{name}/penalties", json={"driver_guid": A, "kind": "time", "value": 20, "reason": "Contacto"})
    races = lambda: api.get(f"{V}/championships/{cid}/races").json()

    def check(r):
        cls = r[0]["classification"]
        assert [e["driver_guid"] for e in cls[:3]] == [B, C, A] and cls[2]["original_position"] == 1 and cls[2]["adjusted_total_ms"] == 620000
        assert r[0]["penalties"] == [{"driver_guid": A, "kind": "time", "value": 20000, "reason": "Contacto", "source": "steward"}]   # nobody's username leaks

    before = races()
    check(before)
    assert api.post(f"{V}/championships/{cid}/archive", json={"confirm": "Publica"}).status_code == 200
    assert before[0]["closed"] is False
    assert races() == [{**r, "closed": True} for r in before]   # the snapshot answers the same once the result file and the penalty rows are gone (and is final)


def test_cut_notices_are_warnings_the_director_confirms_dismisses_or_closes():
    from app.championship import AutoRules
    from app.models import Championship, Notice
    from app.rulebook import CutRule
    from app.stewards.auto import cut_notices, cut_seconds

    rules = AutoRules(cuts_per_step=5, step_seconds=5, max_seconds=12).model_dump()   # the older column: still read, through the rulebook derived from it
    assert [cut_seconds(n, CutRule(**rules)) for n in (4, 5, 9, 10, 99)] == [0, 5, 5, 10, 12]
    assert [cut_seconds(n, CutRule(tolerance=5, cuts_per_step=1, step_seconds=5, max_seconds=5)) for n in (5, 6, 20)] == [0, 5, 5]   # VRL: more than 5 cuts = +5 s
    sid = api.post(f"{V}/servers", json={"name": "t"}).json()["id"]
    f = _result(sid, "cuts.json")
    data = json.loads(f.read_text())
    for lap in data["Laps"]:
        lap["Cuts"] = {"A": 3, "B": 1, "D": 1}.get(lap["DriverName"], 0)   # A: 5 laps x 3 = 15 cuts (cuts cap 12 s, automatic cap 10 s), B: 5 cuts = 5 s, D: 4 laps x 1 = 4 (nothing), C: none
    data["Laps"].append({"DriverName": "C", "DriverGuid": C, "CarId": 2, "LapTime": 0, "Cuts": 50})   # an unfinished lap does not count
    f.write_text(json.dumps(data))
    parsed = parse_result_file(f)
    with Session(engine) as s:
        c = Championship(name="Auto", auto_rules=rules)
        s.add(c)
        s.commit()
        assert cut_notices(s, c, sid, "cuts.json", parsed) == 2
        s.commit()
        assert cut_notices(s, c, sid, "cuts.json", parsed) == 0   # counting the file again changes nothing
        assert cut_notices(s, Championship(name="Off"), sid, "cuts.json", parsed) == 0
    steward = _client("steward")
    url = f"{V}/servers/{sid}/results/cuts.json/penalties"
    assert steward.get(url).json() == []   # a warning is not a penalty: the result is untouched
    got = steward.get(f"{url}/notices").json()
    by = {n["driver_guid"]: n for n in got["notices"]}
    assert got["closed"] is False and by[A]["value"] == 10 and by[A]["penalty_kind"] == "time" and by[B]["value"] == 5 and by[A]["reason"] == "Cortes de pista: 15 (recortada de 12 a 10 s)"
    # confirm A: it becomes a penalty under the steward's name and the warning is gone; a second click finds nothing
    r = steward.post(f"{url}/notices/{by[A]['id']}/confirm")
    assert r.status_code == 201 and r.json()["kind"] == "time" and r.json()["value"] == 10 and "confirmado" in r.json()["reason"]
    assert steward.post(f"{url}/notices/{by[A]['id']}/confirm").status_code == 404
    assert [p["driver_guid"] for p in steward.get(url).json()] == [A]
    # below steward cannot decide
    assert _client("reporter").post(f"{url}/notices/{by[B]['id']}/confirm").status_code == 403
    # close: the warning left (B) is deleted, the result takes no more penalties and its confirmed one stays
    assert steward.post(f"{url}/close").status_code == 204 and steward.post(f"{url}/close").status_code == 204
    assert steward.get(f"{url}/notices").json() == {"closed": True, "notices": []}
    assert steward.post(f"{url}/notices/{by[B]['id']}/confirm").status_code == 409
    assert steward.post(url, json={"driver_guid": B, "kind": "time", "value": 5, "reason": "tarde"}).status_code == 409
    p = steward.get(url).json()[0]
    assert steward.delete(f"{url}/{p['id']}").status_code == 409
    with Session(engine) as s:
        assert cut_notices(s, s.get(Championship, 1) or Championship(name="x", auto_rules=rules), sid, "cuts.json", parsed) == 0   # a closed result gets no new warnings
        assert s.query(Notice).filter_by(server_id=sid).count() == 0


def test_reopen_closed_result_allows_edits_without_restoring_deleted_notices():
    sid, name = _sid_and_file("reopen.json")
    other_sid, other_name = _sid_and_file("other-reopen.json")
    steward = _client("steward")
    url = f"{V}/servers/{sid}/results/{name}/penalties"
    other_url = f"{V}/servers/{other_sid}/results/{other_name}/penalties"
    assert steward.delete(f"{url}/close").status_code == 404
    assert steward.delete(f"{V}/servers/{sid}/results/missing.json/penalties/close").status_code == 404
    from app.models import Notice
    with Session(engine) as sess:
        sess.add(Notice(server_id=sid, filename=name, driver_guid=A, kind="cuts", penalty_kind="time", value=5000, reason="Cortes de pista: 5"))
        sess.commit()
    assert len(steward.get(f"{url}/notices").json()["notices"]) == 1
    assert steward.post(f"{url}/close").status_code == 204
    assert steward.post(f"{other_url}/close").status_code == 204
    assert _client("reporter").delete(f"{url}/close").status_code == 403
    assert steward.delete(f"{url}/close").status_code == 204
    assert steward.delete(f"{url}/close").status_code == 404
    assert steward.get(f"{url}/notices").json() == {"closed": False, "notices": []}
    assert steward.get(f"{other_url}/notices").json()["closed"] is True
    assert steward.post(url, json={"driver_guid": A, "kind": "time", "value": 5, "reason": "Incidente revisado"}).status_code == 201


def test_dismissing_a_notice_deletes_it_without_a_penalty():
    from app.models import Notice
    sid, name = _sid_and_file("dismiss.json")
    with Session(engine) as s:
        s.add(Notice(server_id=sid, filename=name, driver_guid=A, kind="cuts", penalty_kind="time", value=5000, reason="Cortes de pista: 5"))
        s.commit()
        nid = s.query(Notice).filter_by(server_id=sid).one().id
    steward = _client("steward")
    url = f"{V}/servers/{sid}/results/{name}/penalties"
    assert steward.delete(f"{url}/notices/{nid}").status_code == 204 and steward.delete(f"{url}/notices/{nid}").status_code == 404
    assert steward.get(f"{url}/notices").json()["notices"] == [] and steward.get(url).json() == []


def test_stop_and_go_is_charged_as_race_time_and_shown_in_seconds():
    sid, name = _sid_and_file("sg.json")
    url = f"{V}/servers/{sid}/results/{name}/penalties"
    steward = _client("steward")
    assert steward.post(url, json={"driver_guid": A, "kind": "stopgo", "value": 61, "reason": "Pits"}).status_code == 422   # more than a stop-and-go is
    r = steward.post(url, json={"driver_guid": A, "kind": "stopgo", "value": 30, "reason": "Velocidad en pits"})
    assert r.status_code == 201 and r.json()["kind"] == "stopgo" and r.json()["value"] == 30
    got = api.get(f"{V}/servers/{sid}/results/{name}/parsed").json()["classification"]
    assert [e["driver_name"] for e in got] == ["B", "C", "A", "D"] and got[2]["time_penalty_ms"] == 30000 and got[2]["adjusted_total_ms"] == 630000


def test_archiving_a_league_removes_its_notices_and_closing_marks():
    from app.models import Notice, ResultClose
    sid, name = _sid_and_file("arch.json")
    cid = api.post(f"{V}/championships", json={"name": "Limpia"}).json()["id"]
    api.post(f"{V}/championships/{cid}/events", json={"server_id": sid, "filename": name})
    with Session(engine) as s:
        s.add(Notice(server_id=sid, filename=name, driver_guid=A, kind="cuts", value=5000, reason="Cortes de pista: 5"))
        s.add(ResultClose(server_id=sid, filename=name, closed_by="x"))
        s.commit()
    assert api.post(f"{V}/championships/{cid}/archive", json={"confirm": "Limpia"}).status_code == 200
    with Session(engine) as s:
        assert s.query(Notice).filter_by(server_id=sid).count() == 0 and s.query(ResultClose).filter_by(server_id=sid).count() == 0


@pytest.mark.parametrize("cap", [10, 17, 60])
def test_auto_time_cap_uses_applied_snapshot_and_preserves_manual_sanctions(cap):
    from sqlmodel import select

    from app.models import Championship, GiveBackDue, Notice, Server
    from app.stewards.auto import cut_notices, give_back_penalties
    sid, filename = _sid_and_file(f"cap-{cap}.json")
    parsed = parse_result_file(_result(sid, filename))
    for lap in parsed["laps"]:
        lap["cuts"] = 30 if lap["driver_guid"] == A else 0
    with Session(engine) as sess:
        server = sess.get(Server, sid)
        server.session = {**(server.session or {}), "rulebook_snapshot": {
            "neutralization": {"max_auto_time_penalty_s": cap},
            "detectors": {"cuts": {"cuts_per_step": 1, "step_seconds": 30, "max_seconds": 30}}}}
        sess.add(server)
        league = Championship(name="Edited since application", rulebook={
            "neutralization": {"max_auto_time_penalty_s": 1},
            "detectors": {"give_back": {"enabled": False}}})
        sess.add(league)
        sess.flush()
        server.session = {**server.session, "rulebook_league_id": league.id}
        sess.add(server)
        sess.add(ChampionshipEvent(championship_id=league.id, server_id=sid, filename=filename,
                                   rulebook_snapshot=server.session["rulebook_snapshot"]))
        sess.add(GiveBackDue(server_id=sid, driver_guid=A, seconds=30, ts=100, created_by="auto"))
        sess.add(GiveBackDue(server_id=sid, driver_guid=B, seconds=30, ts=100, created_by="director"))
        sess.commit()
        assert give_back_penalties(sess, league, sid, filename, parsed, 200, 0) == 2
        assert cut_notices(sess, league, sid, filename, parsed) == 1
        sess.commit()
        penalties = {p.driver_guid: p for p in sess.exec(select(Penalty).where(Penalty.server_id == sid)).all()}
        assert penalties[A].value == min(30, cap) * 1000
        assert penalties[B].value == 30000 and penalties[B].created_by == "director"
        assert "recortada" not in penalties[B].reason
        notice = sess.exec(select(Notice).where(Notice.server_id == sid)).one()
        assert notice.value == min(30, cap) * 1000
        if cap < 30:
            assert f"recortada de 30 a {cap} s" in penalties[A].reason
            assert f"recortada de 30 a {cap} s" in notice.reason
        else:
            assert "recortada" not in penalties[A].reason
        assert give_back_penalties(sess, league, sid, filename, parsed, 200, 0) == 0
        assert cut_notices(sess, league, sid, filename, parsed) == 0
    # Explicit director time sanction is always 30, even with an applied cap of 10.
    url = f"{V}/servers/{sid}/results/{filename}/penalties"
    response = api.post(url, json={"driver_guid": C, "kind": "time", "value": 30, "reason": "Director"})
    assert response.status_code == 201 and response.json()["value"] == 30
    notices = api.get(f"{url}/notices").json()["notices"]
    confirmed = api.post(f"{url}/notices/{notices[0]['id']}/confirm")
    assert confirmed.status_code == 201 and confirmed.json()["value"] == min(30, cap)
    if cap < 30:
        assert f"recortada de 30 a {cap} s" in confirmed.json()["reason"]


@pytest.mark.parametrize("same_league", [False, True])
def test_result_rules_belong_to_its_league(same_league):
    from sqlmodel import select

    from app.models import Championship, GiveBackDue, Notice, Server
    from app.stewards.auto import cut_notices, give_back_penalties
    sid, filename = _sid_and_file("league-snapshot.json")
    parsed = parse_result_file(_result(sid, filename))
    for lap in parsed["laps"]:
        lap["cuts"] = 30 if lap["driver_guid"] == A else 0
    with Session(engine) as sess:
        league = Championship(name="Result X", rulebook={
            "neutralization": {"max_auto_time_penalty_s": 7},
            "detectors": {"cuts": {"cuts_per_step": 1, "step_seconds": 30, "max_seconds": 30}}})
        other = Championship(name="Current Y")
        sess.add(league)
        sess.add(other)
        sess.commit()
        server = sess.get(Server, sid)
        server.session = {"rulebook_league_id": league.id if same_league else other.id,
            "rulebook_snapshot": {"neutralization": {"max_auto_time_penalty_s": 2},
                "detectors": {"give_back": {"enabled": False}}}}
        sess.add(server)
        sess.add(ChampionshipEvent(championship_id=league.id, server_id=sid, filename=filename,
                                   rulebook_snapshot=server.session["rulebook_snapshot"] if same_league else None))
        sess.add(GiveBackDue(server_id=sid, driver_guid=A, seconds=30, ts=100, created_by="auto"))
        sess.commit()
        assert give_back_penalties(sess, league, sid, filename, parsed, 200, 0) == (0 if same_league else 1)
        assert cut_notices(sess, league, sid, filename, parsed) == (0 if same_league else 1)
        if not same_league:
            sess.flush()
            assert sess.exec(select(Notice).where(Notice.server_id == sid)).one().value == 7000
            assert sess.exec(select(Penalty).where(Penalty.server_id == sid)).one().value == 7000


def test_neutral_dues_become_one_capped_time_penalty_per_driver_and_are_saved_once():
    from sqlmodel import select

    from app.models import Championship, NeutralDue, Server
    from app.racecontrol import save_neutral_dues
    from app.stewards.auto import neutral_penalties
    sid, filename = _sid_and_file("neutral-dues.json")
    parsed = parse_result_file(_result(sid, filename))
    row = {"server_id": sid, "flag_id": 1, "driver_guid": A, "driver_name": "A", "ts": 100.0, "kind": "vsc", "level": 2, "seconds": 10, "reason": "VSC: sectores en rojo tras 2 avisos"}
    save_neutral_dues([row])
    save_neutral_dues([row])   # (the same row again, as after a retry: left as it is)
    with Session(engine) as sess:
        assert len(sess.exec(select(NeutralDue).where(NeutralDue.server_id == sid)).all()) == 1, "saving it twice writes it once"
        server = sess.get(Server, sid)
        server.session = {**(server.session or {}), "rulebook_snapshot": {"neutralization": {"max_auto_time_penalty_s": 15}}}
        sess.add(server)
        league = Championship(name="neutral dues", rulebook={})
        sess.add(league)
        sess.flush()
        server.session = {**server.session, "rulebook_league_id": league.id}
        sess.add(server)
        sess.add(ChampionshipEvent(championship_id=league.id, server_id=sid, filename=filename, rulebook_snapshot=server.session["rulebook_snapshot"]))
        sess.add(NeutralDue(server_id=sid, flag_id=2, driver_guid=A, ts=150, kind="fcy", level=0, seconds=10, reason="FCY: delta total -1.20 s al volver a verde"))
        sess.add(NeutralDue(server_id=sid, flag_id=1, driver_guid=B, ts=100, kind="vsc", level=2, seconds=10, reason="VSC: sectores en rojo tras 2 avisos"))
        sess.add(NeutralDue(server_id=sid, flag_id=1, driver_guid="999", ts=100, kind="vsc", level=2, seconds=10, reason="not in the race"))
        sess.add(NeutralDue(server_id=sid, flag_id=3, driver_guid=B, ts=900, kind="vsc", level=2, seconds=10, reason="after this race"))
        sess.commit()
        assert neutral_penalties(sess, league, sid, filename, parsed, 200, 0) == 2
        sess.commit()
        pens = {p.driver_guid: p for p in sess.exec(select(Penalty).where(Penalty.server_id == sid, Penalty.auto_key.like("neutral:%"))).all()}
        assert pens[A].kind == "time" and pens[A].value == 15000 and pens[A].created_by == "auto", "the dues of a driver are added (20 s) and limited once by the applied cap (15 s), straight onto the result"
        assert "recortada de 20 a 15 s" in pens[A].reason and "VSC" in pens[A].reason and "FCY" in pens[A].reason
        assert pens[B].value == 10000 and "999" not in pens
        states = {(d.driver_guid, d.flag_id): d.state for d in sess.exec(select(NeutralDue).where(NeutralDue.server_id == sid)).all()}
        assert states[(A, 1)] == states[(A, 2)] == states[(B, 1)] == "applied" and states[("999", 1)] == "expired" and states[(B, 3)] == "due", states
        assert neutral_penalties(sess, league, sid, filename, parsed, 200, 0) == 0, "each due is counted once"


def test_drs_offence_is_charged_only_when_the_drive_through_was_never_served():
    from sqlmodel import select

    from app.models import Championship, DrsDue, Server
    from app.stewards.auto import drs_penalties, stage_drs_dues
    sid, filename = _sid_and_file("drs-dues.json")
    parsed = parse_result_file(_result(sid, filename))
    with Session(engine) as sess:
        server = sess.get(Server, sid)
        server.session = {**(server.session or {}), "rulebook_snapshot": {"detectors": {"drs": {"unserved_s": 12}}}}
        sess.add(server)
        league = Championship(name="drs", rulebook={"detectors": {"drs": {"unserved_s": 12}}})
        sess.add(league)
        sess.flush()
        server.session = {**server.session, "rulebook_league_id": league.id}
        sess.add(server)
        sess.add(ChampionshipEvent(championship_id=league.id, server_id=sid, filename=filename, rulebook_snapshot=server.session["rulebook_snapshot"]))
        rows = [dict(server_id=sid, session_key="k", driver_guid=g, period=1, seconds=12, ts=100.0) for g in (A, B)]
        stage_drs_dues(sess, rows)
        stage_drs_dues(sess, rows)   # idempotent: the same offence twice is one row
        stage_drs_dues(sess, [], {(sid, "k", B, 1)})   # B served the drive-through
        sess.commit()
        assert len(sess.exec(select(DrsDue).where(DrsDue.server_id == sid)).all()) == 2
        assert drs_penalties(sess, league, sid, filename, parsed, 200, 0) == 1, "only A never served it"
        sess.commit()
        p = sess.exec(select(Penalty).where(Penalty.server_id == sid, Penalty.driver_guid == A)).one()
        assert p.kind == "time" and p.value == 12000 and p.auto_key.startswith("drs:")
        assert not sess.exec(select(Penalty).where(Penalty.server_id == sid, Penalty.driver_guid == B)).all()
        assert {d.driver_guid: d.state for d in sess.exec(select(DrsDue).where(DrsDue.server_id == sid)).all()} == {A: "applied", B: "applied"}
        assert drs_penalties(sess, league, sid, filename, parsed, 200, 0) == 0, "once"


def test_flag_sanctions_become_time_penalties_unless_the_drive_through_was_served():
    from sqlmodel import select

    from app.models import Championship, FlagDue, Server
    from app.stewards.auto import flag_penalties, stage_flag_dues
    sid, filename = _sid_and_file("flag-dues.json")
    parsed = parse_result_file(_result(sid, filename))
    with Session(engine) as sess:
        server = sess.get(Server, sid)
        server.session = {**(server.session or {}), "rulebook_snapshot": {}}
        sess.add(server)
        league = Championship(name="flags", rulebook={})
        sess.add(league)
        sess.flush()
        server.session = {**server.session, "rulebook_league_id": league.id}
        sess.add(server)
        sess.add(ChampionshipEvent(championship_id=league.id, server_id=sid, filename=filename, rulebook_snapshot={}))
        rows = [dict(server_id=sid, session_key="k", driver_guid=A, kind="blue", seq=1, seconds=10, ts=100.0),   # a drive-through nobody served: its unserved seconds
                dict(server_id=sid, session_key="k", driver_guid=B, kind="blue", seq=1, seconds=10, ts=100.0),   # a drive-through that was served
                dict(server_id=sid, session_key="k", driver_guid=A, kind="blue", seq=2, seconds=5, ts=110.0),    # a ladder step of 5 s
                dict(server_id=sid, session_key="k", driver_guid=B, kind="black", seq=1, seconds=0, ts=120.0)]   # a black flag not obeyed: disqualified
        stage_flag_dues(sess, rows)
        stage_flag_dues(sess, rows)   # idempotent
        stage_flag_dues(sess, [], {(sid, "k", B, "blue", 1)})
        sess.commit()
        assert len(sess.exec(select(FlagDue).where(FlagDue.server_id == sid)).all()) == 4
        assert flag_penalties(sess, league, sid, filename, parsed, 200, 0) == 3
        sess.commit()
        got = sorted(p.value for p in sess.exec(select(Penalty).where(Penalty.server_id == sid, Penalty.driver_guid == A)).all())
        assert got == [5000, 10000] and all(p.auto_key.startswith("flag:") for p in sess.exec(select(Penalty).where(Penalty.server_id == sid)).all())
        assert [(p.kind, p.value) for p in sess.exec(select(Penalty).where(Penalty.server_id == sid, Penalty.driver_guid == B)).all()] == [("dsq", 0)], "B served his drive-through: only the disqualification"
        assert flag_penalties(sess, league, sid, filename, parsed, 200, 0) == 0, "once"


def test_the_systems_own_drive_throughs_never_served_are_capped_seconds_on_the_result():
    """The orange disc not obeyed and a VSC / FCY drive-through are FlagDues too (2026-11-29 audit: before, one given in the last laps cost nothing); their seconds are capped like every automatic time."""
    from sqlmodel import select

    from app.models import Championship, Server
    from app.stewards.auto import flag_penalties, stage_flag_dues
    sid, filename = _sid_and_file("system-dts.json")
    parsed = parse_result_file(_result(sid, filename))
    with Session(engine) as sess:
        server = sess.get(Server, sid)
        league = Championship(name="system dts", rulebook={"neutralization": {"max_auto_time_penalty_s": 10}})
        sess.add(league)
        sess.flush()
        server.session = {**(server.session or {}), "rulebook_snapshot": {}, "rulebook_league_id": league.id}
        sess.add(server)
        sess.add(ChampionshipEvent(championship_id=league.id, server_id=sid, filename=filename, rulebook_snapshot={"neutralization": {"max_auto_time_penalty_s": 10}}))
        stage_flag_dues(sess, [dict(server_id=sid, session_key="k", driver_guid=A, kind="meatball", seq=1, seconds=10, ts=100.0),
                               dict(server_id=sid, session_key="k", driver_guid=B, kind="neutral_dt", seq=1, seconds=25, ts=100.0)])
        sess.commit()
        assert flag_penalties(sess, league, sid, filename, parsed, 200, 0) == 2
        sess.commit()
        got = {p.driver_guid: (p.value, p.reason) for p in sess.exec(select(Penalty).where(Penalty.server_id == sid)).all()}
        assert got[A][0] == 10000 and "Disco naranja" in got[A][1]
        assert got[B][0] == 10000 and "VSC / FCY" in got[B][1], "25 s capped at the rulebook's 10 s"


def test_live_time_penalty_waits_for_the_result_and_keeps_the_director():
    """A +N s the director gave from the live table (LiveDue) becomes ONE time Penalty on the Race result with his seconds and name, uncapped; a driver who is not in the result expires; counting again does nothing."""
    from sqlmodel import select

    from app.models import Championship, LiveDue, Server
    from app.stewards.auto import live_penalties
    sid, filename = _sid_and_file("live-due.json")
    parsed = parse_result_file(_result(sid, filename))
    with Session(engine) as sess:
        server = sess.get(Server, sid)
        server.session = {**(server.session or {}), "rulebook_snapshot": {"neutralization": {"max_auto_time_penalty_s": 5}}}   # a cap that must NOT touch a person's decision
        sess.add(server)
        league = Championship(name="Live dues")
        sess.add(league)
        sess.flush()
        sess.add(ChampionshipEvent(championship_id=league.id, server_id=sid, filename=filename, rulebook_snapshot=server.session["rulebook_snapshot"]))
        sess.add(LiveDue(server_id=sid, driver_guid=A, seconds=30, ts=100, reason="Contacto", created_by="ana"))
        sess.add(LiveDue(server_id=sid, driver_guid="76561190000000099", seconds=10, ts=100, created_by="ana"))   # not in the result
        sess.add(LiveDue(server_id=sid, driver_guid=B, seconds=10, ts=500, created_by="ana"))   # after this race ended
        sess.commit()
        assert live_penalties(sess, league, sid, filename, parsed, 200, 0) == 1
        sess.commit()
        pen = sess.exec(select(Penalty).where(Penalty.server_id == sid)).one()
        assert (pen.driver_guid, pen.kind, pen.value, pen.created_by, pen.reason) == (A, "time", 30000, "ana", "Contacto")
        assert {d.driver_guid: d.state for d in sess.exec(select(LiveDue)).all() if d.server_id == sid} == {A: "applied", "76561190000000099": "expired", B: "due"}
        assert live_penalties(sess, league, sid, filename, parsed, 200, 0) == 0


def test_a_race_no_league_counts_still_shows_its_live_sanctions_once():
    """materialize_penalties: the director's +N s (LiveDue) of a race with no championship becomes a Penalty the first time the result is read; reading again does not repeat it."""
    import os

    from sqlmodel import select

    from app.models import LiveDue
    sid, name = _sid_and_file("nolg.json")
    f = Path(settings.data_dir) / "instances" / str(sid) / "results" / name
    t = f.stat().st_mtime
    with Session(engine) as s:
        s.add(LiveDue(server_id=sid, driver_guid=A, seconds=30, ts=t - 100, reason="Contacto", created_by="ana"))
        s.commit()
    url = f"{V}/servers/{sid}/results/{name}/parsed"
    for _ in range(2):
        parsed = api.get(url).json()
        assert [e["driver_name"] for e in parsed["classification"]][:3] == ["B", "C", "A"]
    with Session(engine) as s:
        assert len(s.exec(select(Penalty).where(Penalty.server_id == sid, Penalty.filename == name)).all()) == 1
    assert os.path.exists(f)
