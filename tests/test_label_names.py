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
