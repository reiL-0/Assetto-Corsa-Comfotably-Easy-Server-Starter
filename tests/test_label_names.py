"""What a NAME may hold (app/schemas/servers.py _label): accents and «|» yes; what breaks a path or an INI no."""
import unicodedata

import pytest

from app.schemas.servers import _label


def test_accents_and_the_pipe_are_names_and_path_or_ini_breakers_are_not():
    for name in ("OPR | Liga GT", "Ángel Ñíguez | Ação #7", "FUN RACE - GT4 / LONDON REDUX", "🏁 PRETEMPORADA | NASCAR MÉXICO — 🇲🇽", "Equipo 👨🏽‍🔧", unicodedata.normalize("NFD", "Ramón")):
        assert _label(name) == unicodedata.normalize("NFC", name)
    for bad in ("|al principio", "/al principio", "../x", "Ａ fullwidth", "a\\b", "a:b", 'a"b', "a\nb", "a'b", "a<b>"):
        with pytest.raises(ValueError):
            _label(bad)


def test_a_driver_or_team_name_is_cleaned_never_refused():
    from app.schemas.servers import EntryIn, ServerIn
    cases = {"Leo's": "Leo’s", 'El "Rayo"': "El ”Rayo”", "GRiD RACING | 1": "GRiD RACING | 1", "a\\b:c": "a-b-c", "x\nNAME=hack": "x NAMEhack",
             "<script>alert(1)</script>": "scriptalert(1)/script", "  .. |Pablo.. ": "Pablo", "Аdmin\u202e": "dmin", "|||": "", "a" * 90: "a" * 60, "": ""}
    for raw, clean in cases.items():
        e = EntryIn(model="m", driver_name=raw, team=raw)
        assert (e.driver_name, e.team) == (clean, clean), raw
        assert EntryIn(model="m", driver_name=clean).driver_name == clean, "cleaning twice changes nothing"
    s = ServerIn(name="ok", entry_list=[{"DRIVERNAME": "Leo's", "TEAM": "a\nb"}], config={"SERVER": {"NAME": "ok"}})
    assert s.entry_list[0] == {"DRIVERNAME": "Leo’s", "TEAM": "a b"}
