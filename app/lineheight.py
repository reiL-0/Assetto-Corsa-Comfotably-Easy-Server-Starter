"""Puts the pace bot's AI lines on the asphalt, when a track is uploaded (its .kn5 are still there).

The game draws a remote car as far from the road as the height it is sent says (it casts a ray down from it), and the pace bot sends the height of the line. A line is not always at the height of
the road it belongs to (fn_spa: its fast lane 0.33 m UNDER the asphalt, its pit lane 0.42 m over it), so every point gets `road + RIDE`, the road being the physical meshes of the .kn5.
After the install, `start` runs `python -m app.lineheight` in the background, as a child with the memory / CPU / time limits of app/kn5map.py (the .kn5 is an uploaded binary): whatever goes wrong, the staged lines stay as they came.
"""

from __future__ import annotations

import bisect
import logging
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
from array import array
from collections import defaultdict
from pathlib import Path

from app import catalog, kn5map, pitentry

log = logging.getLogger("acm.lineheight")

RIDE = 0.29        # metres from the road to the point a car sends (measured on a good line; 0.27 - 0.30)
NEAR = 3.0         # a surface further than this above or below the line is another road (a bridge, a tunnel)
COVER = 0.9        # of the points of a line must have road under them, else the line is not touched and the bot is not offered
GAME_KEYS = ("ROAD", "KERB")   # surfaces of the game itself (system/data/surfaces.ini)
CELL = 8.0
MAX_CELLS = 400    # a triangle over more cells than this is no road
TIMEOUT_S = kn5map.TIMEOUT_S
_gen: dict[str, int] = {}          # track -> the number of its last upload (one manager process)
_one = threading.Semaphore(1)      # ponytail: no cap on the queue (an admin's uploads); a waiting folder older than 2 h is swept by the next upload and its lines stay as they came


def _ground(tris):
    grid = defaultdict(list)
    for t in range(0, len(tris), 9):
        xs, zs = tris[t:t + 9:3], tris[t + 2:t + 9:3]
        if not all(math.isfinite(v) and abs(v) < 1e6 for v in (*xs, *zs)):
            continue
        i0, i1, j0, j1 = int(min(xs) // CELL), int(max(xs) // CELL), int(min(zs) // CELL), int(max(zs) // CELL)
        if (i1 - i0 + 1) * (j1 - j0 + 1) <= MAX_CELLS:
            for i in range(i0, i1 + 1):
                for j in range(j0, j1 + 1):
                    grid[i, j].append(t)

    def at(x, y, z):
        best = None
        for t in grid.get((int(x // CELL), int(z // CELL)), ()):
            x1, y1, z1, x2, y2, z2, x3, y3, z3 = tris[t:t + 9]
            d = (z2 - z3) * (x1 - x3) + (x3 - x2) * (z1 - z3)
            if abs(d) < 1e-9:
                continue
            a = ((z2 - z3) * (x - x3) + (x3 - x2) * (z - z3)) / d
            b = ((z3 - z1) * (x - x3) + (x1 - x3) * (z - z3)) / d
            if min(a, b, 1 - a - b) < -1e-4:
                continue
            h = a * y1 + b * y2 + (1 - a - b) * y3
            if abs(h - y) < NEAR and (best is None or abs(h - y) < abs(best - y)):
                best = h
        return best

    return at


def raised(blob: bytes, ground, closed: bool) -> bytes | None:
    """The .ai line (version 7, as pitentry.read_ai accepted it) with the height of every point put on the road. A point with no road under it moves as much as the nearest one that has it.
    None when too few points have road under them (a model that is missing or is not this track's)."""
    out = bytearray(blob)
    n = struct.unpack_from("<2i", blob)[1]
    pts = [struct.unpack_from("<3f", blob, 16 + 20 * i) for i in range(n)]
    move = [None if (g := ground(*p)) is None else g + RIDE - p[1] for p in pts]
    hits = [i for i, m in enumerate(move) if m is not None]
    if not hits or len(hits) < COVER * n:
        return None
    for i, (_, y, _) in enumerate(pts):
        m = move[i]
        if m is None:
            at = bisect.bisect_left(hits, i)   # (only the hit before and the one after can be the nearest; on a closed line they wrap round)
            near = [hits[at - 1], hits[at % len(hits)]] if closed else hits[max(at - 1, 0):at + 1]
            m = move[min(near, key=lambda k: min(abs(k - i), n - abs(k - i)) if closed else abs(k - i))]
        struct.pack_into("<f", out, 20 + 20 * i, y + m)
    return bytes(out)


def work(track: Path, stage: Path) -> None:
    """(in the child) every staged layout that has its pair of lines and a model that can be read."""
    for d in sorted(stage.iterdir()):
        if not all((d / f).is_file() for f in pitentry.LINES):
            continue
        layout = track if d.name == "-" else track / d.name
        ini = track / ("models.ini" if d.name == "-" else f"models_{d.name}.ini")
        try:
            mods = kn5map.models(ini) if ini.is_file() else [(f"{track.name}.kn5", (0.0, 0.0, 0.0))]
            mods = [(name, off) for name, off in list(dict.fromkeys(mods))[:pitentry.MAX_MODELS] if (track / name).is_file()]
            # First where it is raced (what the track declares, plus the game's own surfaces, which a track may use without declaring them); a custom track that names its road otherwise: any physical mesh
            # (a number in front of its name), which is what the game's ray hits.
            new = [None] * len(pitentry.LINES)
            for keys in (kn5map.surface_keys(layout / "data" / "surfaces.ini") + GAME_KEYS, ("",)):
                tris, budget = array("f"), [kn5map.MAX_TRIS]
                for name, off in mods:
                    kn5map.read_triangles(track / name, keys, off, budget, tris, heights=True)
                ground = _ground(tris)
                new = [done or raised((d / f).read_bytes(), ground, closed=f == "fast_lane.ai") for f, done in zip(pitentry.LINES, new)]   # (a line that came out well is not worked out again over other meshes)
                if None not in new:
                    break
            if None in new:
                raise ValueError("the road of the .kn5 is not under the lines")
            for f, blob in zip(pitentry.LINES, new):
                (d / f".{f}").write_bytes(blob)
            for f in pitentry.LINES:   # (both written before either takes its place: a full disk or the time limit leaves the pair as it came)
                os.replace(d / f".{f}", d / f)
            (d / pitentry.ON_ROAD).touch()
        except Exception as e:   # noqa: BLE001 - an uploaded binary: this layout keeps its lines as they came
            print(f"{d.name}: {e}", file=sys.stderr)


def set_aside(top: Path, lines: Path, scratch: Path) -> Path | None:
    """BEFORE the cut: what the work needs (the .kn5, the models and surfaces inis, the staged lines) goes to a folder of its own in `scratch`, since the install removes the models. None when no layout has lines."""
    if not any((d / f).is_file() for d in lines.iterdir() for f in pitentry.LINES):
        return None
    kn5map.cleanup(scratch, prefix="road-")   # (left by a manager that stopped in the middle)
    root = Path(tempfile.mkdtemp(prefix="road-", dir=scratch))
    try:
        track = root / "track" / top.name
        track.mkdir(parents=True)
        shutil.copytree(lines, root / "lines")
        for f in [*top.glob("*.kn5"), *top.glob("models*.ini")]:
            if f.is_file():
                try:
                    os.link(f, track / f.name)   # (no second copy of a big model on the disk)
                except OSError:
                    shutil.copyfile(f, track / f.name)
        for f in [top / "data" / "surfaces.ini", *top.glob("*/data/surfaces.ini")]:
            if f.is_file():
                (track / f.relative_to(top)).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(f, track / f.relative_to(top))
    except OSError:
        shutil.rmtree(root, ignore_errors=True)
        raise
    return root


def publish(root: Path, track: str, gen: int, before: dict) -> int:
    """Keeps the layouts the child put on the road, if the track was not uploaded again meanwhile and its kept lines are still the ones that were worked on (a delete or an upload of lines alone changes them)."""
    with catalog.mutation_lock:
        if _gen.get(track) != gen:
            return 0
        for d in list((root / "lines").iterdir()):
            kept = pitentry.lines_path(track, "" if d.name == "-" else d.name)
            same = kept and all((kept / f).is_file() and (kept / f).read_bytes() == before.get((d.name, f)) for f in pitentry.LINES)
            if not (same and (d / pitentry.ON_ROAD).is_file()):
                shutil.rmtree(d)
        return pitentry.commit_lines(root / "lines", track)


def forget(track: str) -> None:
    """A new install of the track (with lines or without): work on the older one no longer publishes. The caller holds catalog.mutation_lock."""
    _gen[track] = _gen.get(track, 0) + 1


def start(root: Path, track: str) -> threading.Thread:
    """AFTER the install (the caller holds catalog.mutation_lock, so no older work can publish between the two): the lines are put on the road in the background, one track at a time, and the folder is
    deleted at the end. Until then the bot is not offered on this track. Returns the thread (tests wait on it)."""
    gen = _gen.setdefault(track, 0)
    before = {(d.name, f): (d / f).read_bytes() for d in (root / "lines").iterdir() for f in pitentry.LINES if (d / f).is_file()}

    def run():
        try:
            with _one:
                r = subprocess.run([sys.executable, "-m", "app.lineheight", str(root / "track" / track), str(root / "lines")], capture_output=True, text=True,
                                   timeout=TIMEOUT_S, cwd=str(Path(__file__).resolve().parent.parent), preexec_fn=kn5map._limits)
            if r.returncode or r.stderr.strip():
                log.warning("pace lines of %s: not all put on the road: %s", track, r.stderr.strip()[-500:])
            log.info("pace lines of %s: %d layouts on the road", track, publish(root, track, gen, before))
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("pace lines of %s left as they came: %s", track, e)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    t = threading.Thread(target=run, name=f"lineheight-{track}", daemon=True)
    t.start()
    return t


if __name__ == "__main__":
    work(Path(sys.argv[1]), Path(sys.argv[2]))
