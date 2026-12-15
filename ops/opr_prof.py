#!/usr/bin/env python3
"""Per-function profiler for the manager and the web (stdlib only, Python 3.12+). No app code changes: it launches the app.

    python opr_prof.py run --root /opt/acm/app --out /var/tmp/prof/acm [--minutes 60] -- -m uvicorn app.main:app --port 8080
    python opr_prof.py run --root /opt/oprweb/app --out /var/tmp/prof/web -- /opt/oprweb/app/.venv/bin/gunicorn -w 1 --threads 64 wsgi:app
    python opr_prof.py report /var/tmp/prof/acm [--top 25]

Every 60 s one JSON line per (function, thread group) goes to <out>/prof-<pid>.jsonl, as deltas. Only code under --root is measured.
Columns: calls = finished invocations; wall = start to finish (awaits/yields included); cpu = CPU of the function and what it calls on the same
thread; self = cpu minus the measured functions it calls (libraries and native code count as its own). wall >> cpu means it WAITS (I/O, locks, GIL):
rewriting it in a faster language would not help. After --minutes the measuring switches itself off and the app keeps running.
"""
import argparse
import atexit
import json
import os
import re
import runpy
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

mon = sys.monitoring
E = mon.events
TOOL = mon.PROFILER_ID
LOCAL_EVENTS = E.PY_START | E.PY_RESUME | E.PY_RETURN | E.PY_YIELD   # these can be DISABLEd per code location
GLOBAL_ONLY = E.PY_THROW | E.PY_UNWIND                               # these cannot: filtered by hand

_lock = threading.RLock()   # ponytail: one global lock on the hot path; per-thread buckets if the overhead shows
_tls = threading.local()
_codes: dict = {}           # code -> "module:qualname", or None when not ours
_open: dict = {}            # id(frame) -> wall start of an invocation that has not finished
_stats: dict = {}           # (name, thread group) -> [calls, wall, wall_max, cpu, self]
_write_lock = threading.Lock()   # the flusher and stop() may write at the same time
_root = _out = ""


def _name(code):
    try:
        return _codes[code]
    except KeyError:
        path = code.co_filename
        if not path.startswith("<"):
            path = os.path.realpath(path)   # a script launched by a relative path, a symlinked release folder
        ours = path.startswith(_root) and "site-packages" not in path and "/.venv/" not in path and path != os.path.realpath(__file__)
        name = f"{path[len(_root):].removesuffix('.py')}:{code.co_qualname}" if ours else None
        if not code.co_filename.startswith("<"):   # code made at run time (exec, eval) is not kept alive: it would grow without limit
            _codes[code] = name
        return name


def _row(name):
    key = (name, getattr(_tls, "group", None) or _group())
    row = _stats.get(key)
    if row is None:
        row = _stats[key] = [0, 0, 0, 0, 0]
    return row


def _group():
    _tls.group = group = re.sub(r"[-_ ]?\d+", "", threading.current_thread().name) or "?"   # "Thread-12 (run)" -> "Thread (run)"
    return group


def _stack():
    try:
        return _tls.stack
    except AttributeError:
        _tls.stack = []
        return _tls.stack


def _enter(code, new):
    key = id(sys._getframe(2))   # the monitored frame: alive from start to finish, awaits and yields included
    if new:
        _open[key] = time.perf_counter_ns()
    _stack().append([key, time.thread_time_ns(), 0])   # [frame, cpu at the start of this segment, cpu of measured children]


def _leave(code, name, done):
    cpu_now = time.thread_time_ns()
    key = id(sys._getframe(2))
    stack = _stack()
    cpu = own = 0
    if stack and stack[-1][0] == key:   # else: it started before the profiler did
        _, start, child = stack.pop()
        cpu = cpu_now - start
        own = cpu - child
        if stack:
            stack[-1][2] += cpu
    started = _open.pop(key, None) if done else None
    with _lock:
        row = _row(name)
        row[3] += cpu
        row[4] += own
        if started is not None:
            wall = time.perf_counter_ns() - started
            row[0] += 1
            row[1] += wall
            row[2] = max(row[2], wall)


def _on_start(code, _offset):
    if _name(code) is None:
        return mon.DISABLE
    _enter(code, True)


def _on_resume(code, _offset):
    if _name(code) is None:
        return mon.DISABLE
    _enter(code, False)


def _on_throw(code, _offset, _exc):
    if _name(code) is not None:
        _enter(code, False)


def _on_return(code, _offset, _value):
    name = _name(code)
    if name is None:
        return mon.DISABLE
    _leave(code, name, True)


def _on_yield(code, _offset, _value):
    name = _name(code)
    if name is None:
        return mon.DISABLE
    _leave(code, name, False)


def _on_unwind(code, _offset, _exc):
    name = _name(code)
    if name is not None:
        _leave(code, name, True)


def flush():
    global _stats
    with _lock:
        stats, _stats = _stats, {}
    if not stats:
        return
    t = int(time.time())
    try:
        with _write_lock, open(os.path.join(_out, f"prof-{os.getpid()}.jsonl"), "a", encoding="utf-8") as fh:
            for (name, group), (calls, wall, top, cpu, own) in stats.items():
                fh.write(json.dumps({"t": t, "fn": name, "th": group, "calls": calls, "wall": wall, "max": top, "cpu": cpu, "self": own}) + "\n")
    except OSError as exc:   # a full disk must not take the app down
        print(f"opr_prof: not written: {exc}", file=sys.stderr)


def stop():
    if mon.get_tool(TOOL) != "opr_prof":
        return
    mon.set_events(TOOL, 0)
    flush()
    _open.clear()
    _codes.clear()
    mon.free_tool_id(TOOL)


def _flusher(deadline, every):
    while time.monotonic() < deadline:
        time.sleep(min(every, max(0.1, deadline - time.monotonic())))
        flush()
    stop()


def start(root, out, minutes=60.0, every=60.0):
    global _root, _out
    _root = os.path.realpath(root) + os.sep
    _out = str(out)
    os.makedirs(_out, exist_ok=True)
    mon.use_tool_id(TOOL, "opr_prof")
    for event, callback in ((E.PY_START, _on_start), (E.PY_RESUME, _on_resume), (E.PY_THROW, _on_throw),
                            (E.PY_RETURN, _on_return), (E.PY_YIELD, _on_yield), (E.PY_UNWIND, _on_unwind)):
        mon.register_callback(TOOL, event, callback)
    deadline = time.monotonic() + minutes * 60

    def run_flusher():
        threading.Thread(target=_flusher, args=(deadline, every), name="opr_prof", daemon=True).start()

    def in_child():   # gunicorn forks its worker: threads do not survive a fork, and the parent's numbers are not the child's
        global _lock, _stats, _write_lock
        _lock, _stats, _write_lock = threading.RLock(), {}, threading.Lock()
        _open.clear()
        _stack().clear()   # calls begun in the parent are the parent's, and the thread CPU clock restarts
        if mon.get_tool(TOOL) == "opr_prof":
            run_flusher()

    os.register_at_fork(after_in_child=in_child)
    atexit.register(stop)
    run_flusher()
    mon.set_events(TOOL, LOCAL_EVENTS | GLOBAL_ONLY)


def summarize(directory):
    """(by function, by module, by thread group): name -> [calls, wall, wall_max, cpu, self]."""
    tables = tuple(defaultdict(lambda: [0, 0, 0, 0, 0]) for _ in range(3))
    for path in Path(directory).glob("prof-*.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:   # a line cut by a kill
                continue
            for table, key in zip(tables, (r["fn"], r["fn"].split(":")[0], r["th"])):
                row = table[key]
                for i, field in enumerate(("calls", "wall", "max", "cpu", "self")):
                    row[i] = max(row[i], r[field]) if field == "max" else row[i] + r[field]
    return tables


def report(directory, top=25):
    functions, modules, threads = summarize(directory)

    def table(title, rows, order):
        print(f"\n## {title}\n{'self CPU s':>10} {'CPU s':>8} {'calls':>9} {'wall avg ms':>12} {'wall max ms':>12} {'waits %':>7}  name")
        for name, (calls, wall, peak, cpu, own) in sorted(rows.items(), key=order, reverse=True)[:top]:
            waits = f"{max(0, 100 - 100 * cpu / wall):.0f}" if wall else "-"
            print(f"{own / 1e9:10.2f} {cpu / 1e9:8.2f} {calls:9d} {wall / calls / 1e6 if calls else 0:12.2f} {peak / 1e6:12.1f} {waits:>7}  {name}")

    table("Funciones que más CPU gastan ellas mismas (candidatas a reescribir)", functions, lambda kv: kv[1][4])
    table("Funciones que más tardan de principio a fin (promedio)", functions, lambda kv: kv[1][1] / max(1, kv[1][0]))
    table("Por módulo (usa self CPU: las otras columnas suman llamadas anidadas)", modules, lambda kv: kv[1][4])
    table("Por grupo de hilos (usa self CPU)", threads, lambda kv: kv[1][4])


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--root", required=True)
    run.add_argument("--out", required=True)
    run.add_argument("--minutes", type=float, default=60)
    run.add_argument("--every", type=float, default=60)
    run.add_argument("target", nargs=argparse.REMAINDER, help="-- -m module args...  |  -- script args...")
    rep = sub.add_parser("report")
    rep.add_argument("directory")
    rep.add_argument("--top", type=int, default=25)
    args = ap.parse_args(argv)
    if args.cmd == "report":
        return report(args.directory, args.top)
    target = args.target[1:] if args.target[:1] == ["--"] else args.target
    module = target[:1] == ["-m"]
    if module:
        target = target[1:]
    if not target:
        ap.error("nothing to run")
    sys.argv = target
    sys.path[0] = os.getcwd() if module else os.path.dirname(os.path.abspath(target[0]))
    start(args.root, args.out, args.minutes, args.every)
    if module:
        runpy.run_module(target[0], run_name="__main__", alter_sys=True)
    else:
        runpy.run_path(target[0], run_name="__main__")


if __name__ == "__main__":
    main()
