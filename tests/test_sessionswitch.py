"""app/sessionswitch.py: one change at a time, and a connection that never finishes entering must not block it (FUN, 2026-12-14)."""

import asyncio
import struct
import time
from types import SimpleNamespace

import pytest

from app import gridtimes, sessionswitch as sw
from app.live import acsp

IDX = 0x200
HDR, PTRS, CAR_AT, STRIDE, NAMES, GUIDS = 0x100, 0x140, 0x400, 0x300, 0x3000, 0x3800


class FakeMem:
    """acServer's memory: main.Cars of n cars. `blocked` slots have a connection and no first update. `on_write` runs when the block is lifted."""

    def __init__(self, n, blocked, on_write=None, guids=None):
        self.b = bytearray(0x4000)
        self.on_write = on_write
        self.b[HDR:HDR + 12] = struct.pack("<III", PTRS, n, n)
        for i in range(n):
            base = CAR_AT + STRIDE * i
            self.b[PTRS + 4 * i:PTRS + 4 * i + 4] = struct.pack("<I", base)
            self.b[base + gridtimes.CAR_SESSION_ID] = i
            self.b[base + sw.CAR_CONN:base + sw.CAR_CONN + 4] = struct.pack("<I", 0xdead)
            self.b[base + sw.CAR_FIRST_UPDATE] = 0 if i in blocked else 1
            name = f"Driver {i}".encode()
            self.b[NAMES + 16 * i:NAMES + 16 * i + len(name)] = name
            self.b[base + sw.CAR_NAME:base + sw.CAR_NAME + 8] = struct.pack("<II", NAMES + 16 * i, len(name))
            guid = f"steam{(guids or {}).get(i, i)}".encode()
            self.b[GUIDS + 16 * i:GUIDS + 16 * i + len(guid)] = guid
            self.b[base + sw.CAR_GUID:base + sw.CAR_GUID + 8] = struct.pack("<II", GUIDS + 16 * i, len(guid))

    def flag(self, i):
        return self.b[CAR_AT + STRIDE * i + sw.CAR_FIRST_UPDATE]

    def conn(self, i):
        return struct.unpack("<I", self.b[CAR_AT + STRIDE * i + sw.CAR_CONN:][:4])[0]

    def read(self, addr, n):
        return bytes(self.b[addr:addr + n])

    def write(self, addr, data):
        self.b[addr:addr + len(data)] = data
        if self.on_write:
            self.on_write()

    def close(self):
        pass


class FakeClient:
    def __init__(self, confirm=True):
        self.session_started, self.sent, self.confirm, self.on_next = 1.0, [], confirm, None
        self.session = {"session_type": 1, "time_min": 15}
        self.session_t0 = time.time() - 3600

    def send(self, packet):
        self.sent.append(packet[0])
        if self.on_next and packet[0] == 207:   # acServer: NextSession = index + 1
            self.on_next()
        if self.confirm:
            self.session_started += 1


@pytest.fixture
def world(monkeypatch):
    sw._state.clear()
    sw._ghost_seen.clear()
    for name, v in (("WAIT_LOADING_S", 0.3), ("SELF_MOVE_S", 0.05), ("CONFIRM_S", 0.5), ("COOLDOWN_S", 0.4)):
        monkeypatch.setattr(sw, name, v)
    monkeypatch.setattr(gridtimes, "CARS", HDR)
    monkeypatch.setattr(gridtimes, "CURRENT_INDEX", IDX)
    monkeypatch.setattr(gridtimes, "known_binary", lambda pid, started: True)
    w = SimpleNamespace(client=FakeClient(), mem=None, known=True)
    w.inst = SimpleNamespace(server_id=7, pid=1, started_at=0.0, running=True, acsp=w.client)
    monkeypatch.setattr(sw.supervisor, "get", lambda sid: w.inst if sid == 7 else None)
    monkeypatch.setattr(sw.supervisor, "live", lambda: [w.inst])
    monkeypatch.setattr(gridtimes, "Mem", lambda pid: w.mem)
    monkeypatch.setattr(gridtimes, "known_binary", lambda pid, started: w.known)
    return w


def run(coro):
    return asyncio.run(coro)


def test_a_ghost_connection_is_lifted_and_exactly_one_packet_goes_out(world):
    world.mem = FakeMem(5, blocked={2})
    out = run(sw.request(7, "next", wait=True))
    assert out == {"outcome": "confirmed"}
    assert world.mem.flag(2) == 1
    assert world.client.sent == [acsp.NEXT_SESSION], "one packet, never a second one"


def test_a_driver_who_finishes_loading_by_himself_is_not_touched(world):
    world.mem = FakeMem(5, blocked={2})
    asyncio.run(_finish_loading_soon(world))
    assert world.client.sent == [acsp.NEXT_SESSION]


async def _finish_loading_soon(world):
    async def done_loading():
        await asyncio.sleep(0.1)
        world.mem.b[CAR_AT + STRIDE * 2 + sw.CAR_FIRST_UPDATE] = 1   # his own first update, not our write
    writes = []
    world.mem.on_write = lambda: writes.append(1)
    t = asyncio.create_task(done_loading())
    assert (await sw.request(7, "next", wait=True)) == {"outcome": "confirmed"}
    await t
    assert not writes, "nothing was written for a car that came in by itself"


def test_if_acserver_moves_by_itself_once_unblocked_no_packet_is_sent(world):   # the double jump of 2026-12-14
    def acserver_ends_the_overdue_practice():
        world.client.session_started += 1
    world.mem = FakeMem(5, blocked={2}, on_write=acserver_ends_the_overdue_practice)
    assert run(sw.request(7, "next", wait=True)) == {"outcome": "moved"}
    assert world.client.sent == []


def test_a_second_request_is_refused_while_one_runs_and_a_manual_one_just_after(world):
    world.mem = FakeMem(5, blocked={2})

    async def go():
        first = await sw.request(7, "next")
        assert first == {"queued": True}
        for _ in range(4):   # five clicks on «next session»: one change
            with pytest.raises(sw.SwitchBusy):
                await sw.request(7, "next")
        await sw._state[7]["task"]
        with pytest.raises(sw.SwitchBusy):   # cooldown for the panel
            await sw.request(7, "next")
        await sw.request(7, "next", source="auto", wait=True)   # the manager's own change is not held back by it
        await asyncio.sleep(sw.COOLDOWN_S + 0.05)
        await sw.request(7, "restart", wait=True)

    run(go())
    assert world.client.sent == [acsp.NEXT_SESSION, acsp.NEXT_SESSION, acsp.RESTART_SESSION]


def test_an_unknown_build_is_never_written_to_and_the_packet_is_not_repeated(world):
    world.known = False
    world.mem = FakeMem(5, blocked={2})
    world.client.confirm = False
    out = run(sw.request(7, "next", wait=True))
    assert out == {"outcome": "unconfirmed"}
    assert world.mem.flag(2) == 0
    assert world.client.sent == [acsp.NEXT_SESSION]


def test_the_server_stopping_ends_the_wait(world):
    world.mem = FakeMem(5, blocked={2})

    async def go():
        t = asyncio.create_task(sw.request(7, "next", wait=True))
        await asyncio.sleep(0.1)
        world.inst.running = False
        return await t

    assert run(go()) == {"outcome": "gone"}
    assert world.client.sent == []


def test_the_watchdog_lifts_an_overdue_practice_and_leaves_races_alone(world):
    world.mem = FakeMem(5, blocked={2})
    world.client.session_t0 = time.time() - 15 * 60 - sw.OVERDUE_S + 5   # not overdue yet
    run(sw.watch_tick())
    assert world.mem.flag(2) == 0
    world.client.session_t0 = time.time() - 15 * 60 - sw.OVERDUE_S - 1
    world.client.session["session_type"] = 3   # a race: not touched
    run(sw.watch_tick())
    assert world.mem.flag(2) == 0
    world.client.session["session_type"] = 1
    run(sw.watch_tick())
    assert world.mem.flag(2) == 1 and world.client.sent == [], "it only lifts the block: acServer ends the session itself"


def test_the_layout_check_refuses_a_wrong_header(world):
    mem = FakeMem(5, blocked=set())
    mem.b[HDR:HDR + 12] = struct.pack("<III", 0, 0, 0)
    with pytest.raises(ValueError):
        sw.blockers(mem)


def test_a_duplicate_of_a_driver_already_in_is_removed_after_the_grace_and_only_that(world):
    # cars 0,1 are the same driver (1 is the ghost); car 2 is a driver loading by himself; car 3 never entered and nobody else is him
    world.mem = FakeMem(5, blocked={1, 2, 3}, guids={1: 0})
    run(sw.ghost_tick(now=1000.0))
    assert world.mem.conn(1) != 0, "seen once: not yet"
    run(sw.ghost_tick(now=1000.0 + sw.GHOST_AFTER_S - 1))
    assert world.mem.conn(1) != 0
    run(sw.ghost_tick(now=1000.0 + sw.GHOST_AFTER_S))
    assert world.mem.conn(1) == 0
    assert [world.mem.conn(i) != 0 for i in (0, 2, 3, 4)] == [True] * 4, "the live twin, the loader and the unique unentered car stay"


def test_the_grace_starts_again_when_the_duplicate_stops_being_one(world):
    world.mem = FakeMem(3, blocked={1}, guids={1: 0})
    run(sw.ghost_tick(now=1000.0))
    world.mem.b[CAR_AT + STRIDE + sw.CAR_FIRST_UPDATE] = 1   # it entered after all
    run(sw.ghost_tick(now=1050.0))
    world.mem.b[CAR_AT + STRIDE + sw.CAR_FIRST_UPDATE] = 0
    run(sw.ghost_tick(now=1000.0 + sw.GHOST_AFTER_S))   # 90 s after the first sighting but not 90 s of being a duplicate
    assert world.mem.conn(1) != 0


def test_an_unknown_build_is_never_written_by_the_ghost_sweep(world):
    world.mem, world.known = FakeMem(3, blocked={1}, guids={1: 0}), False
    run(sw.ghost_tick(now=1000.0))
    run(sw.ghost_tick(now=1000.0 + sw.GHOST_AFTER_S))
    assert world.mem.conn(1) != 0


def _at_session(world, index, blocked=(), confirm=True):
    world.mem = FakeMem(5, blocked=set(blocked))
    world.mem.b[IDX:IDX + 4] = struct.pack("<i", index)
    world.client.confirm = confirm
    world.client.on_next = lambda: world.mem.b.__setitem__(slice(IDX, IDX + 4), struct.pack("<i", struct.unpack("<i", world.mem.b[IDX:IDX + 4])[0] + 1))
    return lambda: struct.unpack("<i", world.mem.b[IDX:IDX + 4])[0]


def test_previous_goes_back_one_session_with_a_single_next_packet(world):
    index = _at_session(world, 2)
    assert run(sw.request(7, "previous", wait=True)) == {"outcome": "confirmed"}
    assert world.client.sent == [207] and index() == 1
    index = _at_session(world, 1)   # qualifying -> practice: the index goes through -1
    world.client.sent.clear(); sw._state.clear()
    assert run(sw.request(7, "previous", wait=True)) == {"outcome": "confirmed"}
    assert world.client.sent == [207] and index() == 0


def test_previous_from_the_first_session_or_an_unknown_build_is_refused_and_nothing_is_written(world):
    index = _at_session(world, 0)
    with pytest.raises(sw.SwitchRefused):
        run(sw.request(7, "previous"))
    assert world.client.sent == [] and index() == 0 and not sw._state[7]["busy"]
    index = _at_session(world, 2)
    world.known = False
    with pytest.raises(sw.SwitchRefused):
        run(sw.request(7, "previous"))
    assert world.client.sent == [] and index() == 2


def test_previous_waits_for_the_ghost_to_be_lifted_and_then_goes_back(world):
    index = _at_session(world, 2, blocked={3})
    out = run(sw.request(7, "previous", wait=True))
    assert out == {"outcome": "confirmed"} and world.mem.flag(3) == 1 and world.client.sent == [207] and index() == 1


def test_previous_that_is_not_confirmed_puts_the_index_back(world):
    index = _at_session(world, 2, confirm=False)
    world.client.on_next = None   # the packet is lost: nobody uses the index
    assert run(sw.request(7, "previous", wait=True)) == {"outcome": "unconfirmed"}
    assert index() == 2 and world.client.sent == [207]


def test_previous_writes_nothing_if_the_session_moved_by_itself_and_puts_the_index_back_if_the_send_fails(world):
    index = _at_session(world, 2)
    assert sw._send(world.inst, "previous", 3) is False and index() == 2 and world.client.sent == []   # the request saw index 3, acServer is at 2
    world.client.send = lambda packet: (_ for _ in ()).throw(OSError("socket closed"))
    with pytest.raises(OSError):
        sw._send(world.inst, "previous", 2)
    assert index() == 2
