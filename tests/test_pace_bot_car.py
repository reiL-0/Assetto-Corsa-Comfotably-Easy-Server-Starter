"""The car of the pace bot is the one the session names (`pace_bot_car`), wherever it is in the list: the manager books one slot of that model for the bot's SteamID,
and the REAL acServer of the local simulator gives that slot to the bot (and to nobody else)."""
import re
import threading

import pytest

from test_fake_client import GAME, Rig, fc
from app.services.server_service import book_pace_slot

BOT, D = 76561198000000099, 76561198000000014


def test_the_pace_car_gets_an_extra_slot_and_a_free_one_only_with_no_room():
    rows = [{"MODEL": "a", "SKIN": "s1", "GUID": "1"}, {"MODEL": "pace", "SKIN": "s2"}, {"MODEL": "a", "SKIN": "s3"}]
    out = book_pace_slot(rows, str(BOT), "pace", 4)
    assert out[:3] == rows and (out[3]["MODEL"], out[3]["SKIN"], out[3]["GUID"]) == ("pace", "s2", str(BOT))
    assert book_pace_slot(rows, str(BOT), "", 4)[3]["MODEL"] == "a", "no car chosen: the most common one"
    assert [e.get("GUID") for e in book_pace_slot(rows, str(BOT), "pace", 3)] == ["1", str(BOT), None]
    assert book_pace_slot([{"MODEL": "a", "GUID": "1"}, {"MODEL": "a", "TEAM": "x"}], str(BOT), "", 2) is None
    assert book_pace_slot(rows, "", "pace", 4) == rows
    shared = [{"MODEL": "a", "GUID": f"1;{BOT}"}]
    assert book_pace_slot(shared, str(BOT), "", 4) == shared


@pytest.mark.parametrize("pickup", [0, 1])
def test_the_real_acserver_gives_the_bot_its_booked_slot_whatever_it_asks_for(tmp_path, pickup):
    rig = Rig(tmp_path, plugin=False, guids=[str(D), "", str(BOT)])
    try:
        rig.srv.kill(); rig.srv.wait()
        entry = rig.dir / "cfg" / "entry_list.ini"
        head, _, tail = entry.read_text().rpartition("[CAR_2]")
        entry.write_text(head + "[CAR_2]" + re.sub(r"MODEL=.*", "MODEL=pace_x", tail, count=1))
        cfg = rig.dir / "cfg" / "server_cfg.ini"
        cfg.write_text(re.sub(r"(?m)^PICKUP_MODE_ENABLED=\d", f"PICKUP_MODE_ENABLED={pickup}", re.sub(r"(?m)^CARS=(.*)", r"CARS=\1;pace_x", cfg.read_text())))
        assert f"PICKUP_MODE_ENABLED={pickup}" in cfg.read_text()
        rig.restart()
        bot = fc.FakeDriver("127.0.0.1", GAME, guid=BOT, name="Pace Car", **({"car": "pace_x"} if pickup else {})).connect()   # without pickup it may ask for anything; with it, the bot asks for its car
        rig.drivers.append(bot)
        threading.Thread(target=rig._drive, args=(bot,), daemon=True).start()
        other = fc.FakeDriver("127.0.0.1", GAME, guid=D, name="Dani").connect()
        rig.drivers.append(other)
        assert bot.session_id == 2 and other.session_id == 0
    finally:
        rig.close()


def test_the_bot_asks_for_the_car_the_session_chose(monkeypatch):
    import io
    import json

    from test_pace_bot import pb
    def answer(state):
        monkeypatch.setattr(pb.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(json.dumps(state).encode()))
        return pb.wanted("http://x", 1)
    assert answer({"pace_source": "bot", "pace_bot_car": "pace_x"}) == "pace_x"
    assert answer({"pace_source": "bot"}) is True and answer({"pace_source": "off", "pace_bot_car": "pace_x"}) is False


def test_with_no_slot_for_its_car_the_bot_takes_one_the_server_has(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from test_pace_bot import pb
    cfg = tmp_path / "instances" / "3" / "cfg"
    cfg.mkdir(parents=True)
    (cfg / "server_cfg.ini").write_text("[SERVER]\nCARS=full;free\n")
    tried = []

    class Driver:
        def __init__(self, *a, car, tyre, **k):
            self.car, self.tyre = car, tyre

        def connect(self):
            tried.append(self.car)
            if self.car != "free":
                raise pb.fc.Refused("no slots available")
            return self

    monkeypatch.setattr(pb.fc, "FakeDriver", Driver)
    args = SimpleNamespace(host="h", port=1, guid=1, name="n", car="gone", tyre="S", password="", server=3, lines=str(tmp_path / "pace_lines"))
    d = pb.join(args, "")
    assert tried == ["gone", "full", "free"] and d.car == "free" and d.tyre == ""
