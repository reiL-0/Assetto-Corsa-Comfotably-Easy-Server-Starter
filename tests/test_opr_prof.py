"""ops/opr_prof.py: run a small app under it and check what it logs (a subprocess: it takes over sys.monitoring)."""
import importlib.util
import subprocess
import sys
from pathlib import Path

PROF = Path(__file__).parents[1] / "ops" / "opr_prof.py"

APP = """
import asyncio, os, threading, time

def burn():
    end = time.thread_time() + 0.05
    while time.thread_time() < end:
        pass

def outer():
    burn()

async def waits():
    await asyncio.sleep(0.05)

def gen():
    yield 1
    yield 2

def boom():
    raise ValueError

async def main():
    await asyncio.gather(waits(), waits())

outer()
asyncio.run(main())
list(gen())
g = gen(); next(g); g.close()
try:
    boom()
except ValueError:
    pass
t = threading.Thread(target=burn, name="worker-7"); t.start(); t.join()
def forks():
    return os.fork()

pid = forks()   # the call began in the parent: only the parent counts it
if pid == 0:
    outer()
    time.sleep(0.5)   # the child's own flusher has to write this
    os._exit(0)
os.waitpid(pid, 0)
"""


def test_profile_of_a_small_app(tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "demo.py").write_text(APP)
    out = tmp_path / "out"
    subprocess.run([sys.executable, str(PROF), "run", "--root", str(app), "--out", str(out), "--every", "0.1", "--", str(app / "demo.py")], check=True, timeout=30)
    spec = importlib.util.spec_from_file_location("opr_prof", PROF)
    prof = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(prof)
    functions, modules, threads = prof.summarize(out)
    calls, wall, peak, cpu, own = functions["demo:outer"]
    assert calls == 2, "parent and forked child"
    assert cpu >= 90e6 and own < 20e6, "outer's CPU belongs to burn"
    assert functions["demo:burn"][4] >= 140e6
    calls, wall, peak, cpu, _ = functions["demo:waits"]
    assert calls == 2 and peak >= 45e6 and cpu < 20e6, "start to finish across the await, not CPU"
    assert functions["demo:gen"][0] == 2, "one exhausted, one closed half way"
    assert functions["demo:boom"][0] == 1
    assert functions["demo:forks"][0] == 1, "the child does not inherit calls in flight"
    assert list(modules) == ["demo"], "only code under --root"
    assert "worker" in threads
    assert len(list(out.glob("prof-*.jsonl"))) == 2
    prof.report(out)
