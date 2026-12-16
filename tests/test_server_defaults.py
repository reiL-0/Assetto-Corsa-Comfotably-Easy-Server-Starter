"""Settings every server has without anybody touching it (owner, 2026-12-16): votes blocked, the pace bot when nobody is named, stewards recording, anti-cheat warning."""
import pytest

from app import anticheat_action, pitentry
from app.config import settings
from app.models import Server, Setting
from app.schemas.servers import SessionIn
from app.services import server_service as ss


@pytest.mark.parametrize("server_keys, options, blocked", [
    ({}, None, True),                                                                    # a new server: without the keys acServer passes a vote with ONE voter
    ({"VOTING_QUORUM": 80, "KICK_QUORUM": 85, "VOTE_DURATION": 20}, {}, True),           # AC's template, an uploaded ini, an old event
    ({"VOTING_QUORUM": 80, "KICK_QUORUM": 85, "VOTE_DURATION": 20}, {"block_votes": False}, False),   # unticked on purpose
])
def test_the_config_that_acserver_reads_blocks_votes_unless_unticked(server_keys, options, blocked):
    s = Server(id=1, name="x", base_port=9600, config={"SERVER": dict(server_keys)}, session=None if options is None else {"options": options})
    cfg = ss.with_vote_block(s.config, s.session)
    assert ss.votes_blocked(cfg["SERVER"]) is blocked
    assert s.config["SERVER"] == server_keys, "what is stored is not rewritten"


@pytest.mark.parametrize("source, steam, ready, expected", [
    ("real", None, True, "bot"),
    ("real", "76561198000000001", True, "real"),   # a person was named
    ("real", None, False, "real"),                 # the track has no AI lines: as before
    ("off", None, True, "off"),                    # «no pace car» is a choice
])
def test_a_session_that_names_no_pace_car_gets_the_bot(monkeypatch, source, steam, ready, expected):
    monkeypatch.setattr(settings, "pace_bot_steam_id", "76561198000000100")
    monkeypatch.setattr(pitentry, "bot_ready", lambda *a: ready)
    body = SessionIn.model_construct(track="t", track_config="", pace_source=source, pace_steam_id=steam)
    assert ss.default_pace(body).pace_source == expected


def test_a_manager_without_a_bot_keeps_no_pace_car(monkeypatch):
    monkeypatch.setattr(settings, "pace_bot_steam_id", "")
    monkeypatch.setattr(pitentry, "bot_ready", lambda *a: True)
    assert ss.default_pace(SessionIn.model_construct(track="t", track_config="", pace_source="real", pace_steam_id=None)).pace_source == "real"


def test_new_servers_record_incidents_and_warn_about_cheats():
    assert Server(name="x", base_port=1).stewards == "shadow"

    class Sess:
        def __init__(self, row): self.row = row
        def get(self, *_): return self.row
    assert anticheat_action.mode(Sess(None), 99) == "warn"
    assert anticheat_action.mode(Sess(Setting(key="anticheat_action", value={"1": "kick"})), 99) == "warn"
    assert anticheat_action.mode(Sess(Setting(key="anticheat_action", value={"99": "off"})), 99) == "off"
