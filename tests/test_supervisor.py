import asyncio
import os
import shlex
import sys

from app import supervisor
from app.config import settings
from app.live import acsp


def test_start_capture_stop(tmp_path, monkeypatch):
    script = tmp_path / "fake_acserver.py"
    script.write_text(
        "import time\nwhile True:\n    print('tick', flush=True)\n    time.sleep(0.1)\n"
    )
    cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"
    monkeypatch.setattr(settings, "acserver_cmd", cmd)

    async def scenario():
        inst = await supervisor.start(99, tmp_path)
        try:
            for _ in range(60):   # the log is followed every WATCH_EVERY: wait for it instead of guessing how long a loaded machine takes
                if any("tick" in line for line in inst.log):
                    break
                await asyncio.sleep(0.1)
            assert inst.running
            assert any("tick" in line for line in inst.log)
        finally:
            await supervisor.stop(99)
        assert not inst.running

    asyncio.run(scenario())


def test_idle_instance_is_stopped_but_one_with_cars_is_not(tmp_path, monkeypatch):
    script = tmp_path / "fake_acserver.py"
    script.write_text("import time\ntime.sleep(60)\n")
    monkeypatch.setattr(
        settings, "acserver_cmd", f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"
    )
    monkeypatch.setattr(settings, "idle_stop_seconds", 1)
    monkeypatch.setattr(settings, "pace_bot_steam_id", "76561198000000100")
    monkeypatch.setattr(supervisor, "IDLE_POLL", 0.1)

    async def scenario():
        busy = await supervisor.start(97, tmp_path)
        idle = await supervisor.start(98, tmp_path)
        idle.acsp = acsp.ACSPClient(0)
        idle.acsp.cars[5] = {"car_id": 5, "driver_guid": "76561198000000100"}   # the pace bot alone: nobody
        busy.acsp = acsp.ACSPClient(0)
        busy.acsp.cars[0] = {"car_id": 0}
        try:
            await asyncio.sleep(1.6)
            assert not idle.running
            assert busy.running
        finally:
            await supervisor.stop(97)
            await supervisor.stop(98)

    asyncio.run(scenario())


def test_a_running_server_survives_the_manager_and_is_adopted(tmp_path, monkeypatch):
    """The manager 'restarts' (registry lost) while the server keeps running; the new manager takes it back, tails its log
    and can stop it."""
    script = tmp_path / "fake_acserver.py"
    script.write_text("import time\nwhile True:\n    print('tick', flush=True)\n    time.sleep(0.1)\n")
    monkeypatch.setattr(settings, "acserver_cmd", f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}")

    async def scenario():
        first = await supervisor.start(95, tmp_path)
        pid = first.pid
        await asyncio.sleep(0.4)
        assert (tmp_path / "server.pid").exists()
        # --- the manager dies: all its in-memory state and tasks go, the server process does not
        first._reader.cancel()
        supervisor._instances.clear()
        assert supervisor._alive(pid)

        again = await supervisor.adopt(95, tmp_path)
        assert again is not None and again.pid == pid and again.running and supervisor.get(95) is again
        before = len(again.log)
        await asyncio.sleep(0.6)
        assert len(again.log) > before, "the log is followed again"
        await again.stop()
        assert not supervisor._alive(pid) and not (tmp_path / "server.pid").exists()
        first.proc._transport.close()  # let the event loop drop the now-finished child

    asyncio.run(scenario())


def test_adopt_ignores_stale_and_foreign_pid_files(tmp_path, monkeypatch):
    script = tmp_path / "fake_acserver.py"
    script.write_text("import time\ntime.sleep(30)\n")
    monkeypatch.setattr(settings, "acserver_cmd", f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}")

    async def scenario():
        assert await supervisor.adopt(94, tmp_path) is None                      # no pid file
        (tmp_path / "server.pid").write_text('{"pid": 999999}')
        assert await supervisor.adopt(94, tmp_path) is None and not (tmp_path / "server.pid").exists()   # dead pid: file cleaned
        (tmp_path / "server.pid").write_text('{"pid": %d}' % os.getpid())        # alive, but it is this test, not an acServer
        assert await supervisor.adopt(94, tmp_path) is None

    asyncio.run(scenario())



def test_a_busy_plugin_port_does_not_leave_the_server_unowned(tmp_path, monkeypatch):
    """The ACSP socket could not be bound (an earlier run's socket still closing): the acServer is still registered, and the socket is
    connected as soon as the port frees up."""
    script = tmp_path / "fake_acserver.py"
    script.write_text("import time\ntime.sleep(60)\n")
    monkeypatch.setattr(settings, "acserver_cmd", f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}")
    calls, client = [], object()

    async def fake_connect(*a, **k):
        calls.append(1)
        if len(calls) <= 3:
            raise OSError("could not bind to local_addr")
        return client
    monkeypatch.setattr(acsp, "connect", fake_connect)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(supervisor.asyncio, "sleep", lambda s: real_sleep(0.01))

    async def scenario():
        inst = await supervisor.start(98, tmp_path, acsp_local_port=1, acsp_remote_port=2)
        try:
            assert supervisor.get(98) is inst and inst.acsp is None   # registered even though the socket failed
            for _ in range(100):
                if inst.acsp:
                    break
                await real_sleep(0.02)
            assert inst.acsp is client
        finally:
            inst.acsp = None   # (a stand-in object: nothing to close)
            await supervisor.stop(98)

    asyncio.run(scenario())


def test_simultaneous_starts_spawn_one_process(tmp_path, monkeypatch):
    script = tmp_path / "fake_acserver.py"
    script.write_text("import time\ntime.sleep(60)\n")
    monkeypatch.setattr(settings, "acserver_cmd", f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}")

    async def scenario():
        res = await asyncio.gather(*(supervisor.start(98, tmp_path) for _ in range(3)), return_exceptions=True)
        try:
            assert sum(isinstance(r, supervisor.Instance) for r in res) == 1
            assert all(isinstance(r, RuntimeError) for r in res if not isinstance(r, supervisor.Instance))
        finally:
            await supervisor.stop(98)
        # a failed start must release the lock: the next valid attempt works
        monkeypatch.setattr(settings, "acserver_cmd", "/nonexistent/acServer")
        try:
            await supervisor.start(98, tmp_path)
        except OSError:
            pass
        monkeypatch.setattr(settings, "acserver_cmd", f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}")
        await asyncio.wait_for(supervisor.start(98, tmp_path), 5)
        await supervisor.stop(98)

    asyncio.run(scenario())


def test_an_idle_watch_never_stops_an_instance_that_is_no_longer_the_registered_one(tmp_path, monkeypatch):
    """An apply/restart replaces the instance; the old one's idle watch must not touch the server (it stops through the per-server lock, and only if still registered)."""
    script = tmp_path / "fake_acserver.py"
    script.write_text("import time\ntime.sleep(60)\n")
    monkeypatch.setattr(settings, "acserver_cmd", f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}")
    monkeypatch.setattr(settings, "idle_stop_seconds", 1)
    monkeypatch.setattr(supervisor, "IDLE_POLL", 0.1)

    async def scenario():
        old = await supervisor.start(96, tmp_path)
        old.acsp = acsp.ACSPClient(0)           # connected, nobody on track: it counts as idle
        del supervisor._instances[96]           # ...but a restart already took its place in the registry
        try:
            await asyncio.sleep(1.6)
            assert old.running                  # its idle watch gave up instead of stopping a server it no longer owns
        finally:
            await old.stop()

    asyncio.run(scenario())
