"""Endurance against the REAL acServer of the local simulator (fake drivers, ops/fake_client.py) and the manager's real ACSPClient.

Phase 0 of docs/endurance.md as far as it can be answered without the game: what acServer does with a GUID «a;b» (a shared car) and with a pool of spectator slots,
and what the manager's board, stints and reminders make of it. NOT covered (client side, needs the game): fuel and damage kept or reset on a swap, the CSP hub.
Uses the simulator's ports like tests/test_fake_client.py: do not run two plain runs at once."""
import asyncio
import json
import threading
import time

import pytest

from test_fake_client import GAME, PLUGIN_ME, PLUGIN_SRV, Rig, fc
from app import endurance
from app.live import acsp as acsp_mod

A, B, C, D = 76561198000000011, 76561198000000012, 76561198000000013, 76561198000000014


def _spawn(rig, guid, name):
    d = fc.FakeDriver("127.0.0.1", GAME, guid=guid, name=name).connect()
    rig.drivers.append(d)
    threading.Thread(target=rig._drive, args=(d,), daemon=True).start()
    return d


def _lap(d, ms, cuts=0):
    """A lap of a driver on the move: the car goes round the track's spline for a moment, then the line is crossed."""
    d.set_speed(45)
    for i in range(6):
        d.place(0.0, 0.0, 0.0, norm=i / 6)
        time.sleep(0.05)
    d.lap(ms, cuts)
    time.sleep(0.3)


async def _until(cond, secs=10.0):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        await asyncio.sleep(0.1)
    return cond()


async def _stop(client):
    if client.transport:
        client.transport.close()
    for t in (client.grid_task, getattr(client, "_hello", None), getattr(client, "_sweep", None)):
        if t:
            t.cancel()


def test_a_driver_swap_keeps_the_car_its_laps_and_writes_the_stints(tmp_path):
    rig = Rig(tmp_path, plugin=False, guids=[f"{A};{B}", str(C), str(D)])

    async def run():
        client = await acsp_mod.connect(7801, remote_port=PLUGIN_SRV, local_port=PLUGIN_ME, car_slots=3)
        client.board.shared = frozenset({0})
        client.board.slot_guids = {0: (str(A), str(B))}
        client.endurance_rules = {"max_stint_min": 2, "min_drive_min": 0, "warn_before_min": 1}
        try:
            c = await asyncio.to_thread(_spawn, rig, C, "Carla")           # a driver of a car of his own: nothing about him changes
            a = await asyncio.to_thread(_spawn, rig, A, "Ana")
            seen = {"a_slot": a.session_id, "c_slot": c.session_id}
            a.chat(f"HLHWHO:{A}:Ana")        # what the hub of each client says when it loads (ac.getUserSteamID)
            c.chat(f"HLHWHO:{C}:Carla")      # (Carla's car is not shared: ignored)
            await asyncio.sleep(0.6)
            seen["a_ack"] = any(isinstance(e[2], (bytes, bytearray)) and f"HLHWHOOK:{A}".encode("utf-32-le") in bytes(e[2]) for e in a.events)
            seen["c_ack"] = any(isinstance(e[2], (bytes, bytearray)) and "HLHWHOOK".encode("utf-32-le") in bytes(e[2]) for e in c.events)
            for ms in (91000, 90000):
                await asyncio.to_thread(_lap, a, ms)
            await asyncio.to_thread(a.disconnect)
            await _until(lambda: not client.board.drivers or all(not d.connected for d in client.board.drivers if d.car_id == 0))
            b = await asyncio.to_thread(_spawn, rig, B, "Beto")            # the second driver of the SAME entry
            seen["b_slot"] = b.session_id
            b.chat(f"HLHWHO:{B}:Beto")
            await asyncio.sleep(0.6)
            seen["b_ack"] = any(isinstance(e[2], (bytes, bytearray)) and f"HLHWHOOK:{B}".encode("utf-32-le") in bytes(e[2]) for e in b.events)
            await asyncio.to_thread(_lap, b, 89000)
            await asyncio.sleep(1)
            return client, seen
        finally:
            await _stop(client)

    try:
        client, seen = asyncio.run(run())
        assert seen["a_slot"] == 0 and seen["b_slot"] == 0, "the swap must reach the shared car for both"
        assert seen["c_slot"] != 0
        rows = {d.car_id: d for d in client.board.drivers}
        assert rows[0].laps == 3, f"the swap kept the laps: {rows[0].laps}"
        # What the REAL acServer tells the plugin (measured here, docs/endurance.md): for a shared car the FIRST Steam ID of the entry and the entry's DRIVERNAME for everyone. The driver's own script
        # (the hub) says who he is in the chat (HLHWHO:<steam id>:<name>), the manager checks it against the car's list and writes the stint with it.
        assert seen["a_ack"] and seen["b_ack"] and not seen["c_ack"], seen
        assert [(s["guid"], s["name"], s["verified"]) for s in rows[0].stints] == [(str(A), "Ana", True), (str(B), "Beto", True)], rows[0].stints
        assert rows[1].stints[0]["guid"] == str(C) and rows[1].verified
        rep = {r["car_id"]: r for r in endurance.report(client.board, client.endurance_rules, time.time())}
        assert [r["name"] for r in rep[0]["runs"]] == ["Ana", "Beto"], "two drivers, two runs"
    finally:
        rig.close()
