#!/usr/bin/env python3
"""Pit boxes of the tracks of an Assetto Corsa installation, for the pace bot: <out>/<track>/<layout or ->.json = {"<slot>": [x, y, z]} (the AC_PIT_N dummies of the .kn5).
Run on a PC that has the game, then copy <out> to the manager's <data_dir>/pace_pits.   Usage: extract_pits.py <assettocorsa/content/tracks> <out> [track ...]"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import kn5map   # noqa: E402


def layouts(track: Path):
    """(layout, [(kn5, offset)]) of a track folder: models.ini / models_<layout>.ini, else <track>.kn5."""
    inis = sorted(p for p in track.glob("models*.ini") if p.name == "models.ini" or p.name.startswith("models_"))
    for ini in inis:
        yield ini.stem[7:] or "-", [(track / f, pos) for f, pos in kn5map.models(ini)]
    if not inis:
        yield "-", [(track / f"{track.name}.kn5", (0.0, 0.0, 0.0))]


def pits_of(files) -> dict:
    pits: dict = {}
    for path, offset in files:
        if path.is_file():
            kn5map.read_triangles(path, (), offset, pits=pits)
    return pits


def main(root: str, out: str, *only: str):
    for track in sorted(p for p in Path(root).iterdir() if p.is_dir() and (not only or p.name in only)):
        for layout, files in layouts(track):
            dest = Path(out) / track.name / f"{layout}.json"
            dest.unlink(missing_ok=True)   # (a track that changed must not keep the old boxes)
            try:
                pits = pits_of(files)
            except (ValueError, OSError) as e:
                print(f"{track.name}/{layout}: {e}")
                continue
            if pits:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(json.dumps({str(k): v for k, v in sorted(pits.items())}))
            print(f"{track.name}/{layout}: {len(pits)} boxes")


if __name__ == "__main__":
    main(*sys.argv[1:])
