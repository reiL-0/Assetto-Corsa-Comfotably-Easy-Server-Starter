"""The AI lines of an uploaded track are put on the road of its .kn5 (app/lineheight.py), and the pace bot sends the slope."""
import math
import shutil
import struct

import pytest

from app import lineheight as lh
from app import pitentry
from test_kn5map import SQUARE, _kn5, _mesh
from test_pace_bot import pb


def _line(pts):
    return struct.pack("<4i", 7, len(pts), 0, 0) + b"".join(struct.pack("<3ffi", *p, 0.0, i) for i, p in enumerate(pts)) + b"tail"


def _ys(blob):
    return [round(struct.unpack_from("<f", blob, 20 + 20 * i)[0], 2) for i in range(struct.unpack_from("<2i", blob)[1])]


def test_every_point_goes_on_the_road_and_one_with_none_moves_like_its_neighbour(monkeypatch):
    monkeypatch.setattr(lh, "COVER", 0.5)
    tris = lh.array("f", [0, 1, 0, 20, 3, 0, 0, 1, 10,   20, 3, 0, 20, 3, 10, 0, 1, 10,   0, 20, 0, 20, 20, 0, 0, 20, 10])   # a 10 % ramp, and a bridge far above
    ground = lh._ground(tris)
    blob = _line([(2, 0.5, 5), (10, 3.0, 5), (500, 7.0, 5)])
    out = lh.raised(blob, ground, closed=False)
    assert _ys(out) == [round(1.2 + lh.RIDE, 2), round(2.0 + lh.RIDE, 2), round(7.0 - 1.0 + lh.RIDE, 2)]
    assert len(out) == len(blob) and out.endswith(b"tail")
    assert lh.raised(blob, lambda *p: None, closed=True) is None, "no road: not touched"
    monkeypatch.setattr(lh, "COVER", 0.9)
    assert lh.raised(blob, ground, closed=False) is None, "road under 2 of 3: not enough"


def test_a_gap_over_the_end_of_a_closed_line_takes_the_neighbour_round_the_loop(monkeypatch):
    monkeypatch.setattr(lh, "COVER", 0.0)
    road = {1: 0.0, 6: 10.0}   # (x of the point -> its road)
    blob = _line([(i, 1.0, 0) for i in range(10)])
    ground = lambda x, y, z: road.get(int(x))
    assert _ys(lh.raised(blob, ground, closed=True))[9] == round(0.0 + lh.RIDE, 2)
    assert _ys(lh.raised(blob, ground, closed=False))[9] == round(10.0 + lh.RIDE, 2)


def test_the_bot_pitches_up_uphill():
    up = pb.Spline([(0.0, 0.0, 0.0), (0.0, 1.0, 10.0), (0.0, 2.0, 20.0)], False)
    bot = pb.PaceBot(up, up)
    bot.path, bot.s = "pit", 10.0
    assert math.isclose(bot.pitch(), math.atan(0.1), abs_tol=1e-3)


@pytest.mark.parametrize("mesh, surfaces", [
    ("1ROAD", ""),                                                  # the game's own road, not declared by the track
    ("1TARMAC", "[SURFACE_0]\nKEY=TARMAC\nIS_VALID_TRACK=1\n"),     # a declared custom surface
    ("7ZZ_ODD", ""),                                                # a custom name nobody declares: still a physical mesh
])
def test_any_track_gets_its_lines_on_the_road(tmp_path, mesh, surfaces):
    track, stage = tmp_path / "t", tmp_path / "stage"
    (track / "data").mkdir(parents=True)
    (track / "data" / "surfaces.ini").write_text(surfaces)
    (track / "t.kn5").write_bytes(_kn5([_mesh(mesh, SQUARE, [0, 1, 2, 0, 2, 3])]))
    (stage / "-").mkdir(parents=True)
    for f in pitentry.LINES:
        (stage / "-" / f).write_bytes(_line([(10, -0.4, 10), (60, -0.4, 20)]))
    lh.work(track, stage)
    assert (stage / "-" / pitentry.ON_ROAD).is_file() and _ys((stage / "-" / "fast_lane.ai").read_bytes()) == [lh.RIDE, lh.RIDE]


def test_the_line_that_is_on_the_road_is_not_moved_to_another_mesh_for_the_other_line(tmp_path):
    track, stage = tmp_path / "t", tmp_path / "stage"
    (track / "data").mkdir(parents=True)
    near = [(x, -0.3, z) for x, _, z in SQUARE]   # an odd mesh closer to the lines than the road
    pit = [(x + 200, 0, z) for x, _, z in SQUARE]
    (track / "t.kn5").write_bytes(_kn5([_mesh("1ROAD", SQUARE, [0, 1, 2, 0, 2, 3]), _mesh("1ODD", near, [0, 1, 2, 0, 2, 3]), _mesh("1BOXES", pit, [0, 1, 2, 0, 2, 3])]))
    (stage / "-").mkdir(parents=True)
    for f, x in zip(pitentry.LINES, (10, 210)):
        (stage / "-" / f).write_bytes(_line([(x, -0.4, 10), (x + 50, -0.4, 20)]))
    lh.work(track, stage)
    assert [_ys((stage / "-" / f).read_bytes()) for f in pitentry.LINES] == [[lh.RIDE] * 2] * 2


@pytest.mark.parametrize("meanwhile", [None, "upload", "lines"])
def test_in_the_background_after_the_install(tmp_path, meanwhile):
    top, staged = tmp_path / "up" / "bgroad", tmp_path / "staged"
    (top / "data").mkdir(parents=True)
    (top / "bgroad.kn5").write_bytes(_kn5([_mesh("1ROAD", SQUARE, [0, 1, 2, 0, 2, 3])]))
    (staged / "-").mkdir(parents=True)
    for f in pitentry.LINES:
        (staged / "-" / f).write_bytes(_line([(10, -0.4, 10), (60, -0.4, 20)]))
    root = lh.set_aside(top, staged, tmp_path)
    shutil.rmtree(top)   # (the install cuts the models)
    pitentry.commit_lines(staged, "bgroad")
    kept = pitentry.lines_path("bgroad", "")
    with lh.catalog.mutation_lock:   # (the thread cannot publish until what happens meanwhile has happened)
        t = lh.start(root, "bgroad")
        assert not (kept / pitentry.ON_ROAD).exists()
        if meanwhile == "upload":
            lh.forget("bgroad")
        if meanwhile == "lines":
            (kept / "pit_lane.ai").write_bytes(_line([(10, 7, 10), (60, 7, 20)]))
    t.join(60)
    assert (kept / pitentry.ON_ROAD).is_file() is (meanwhile is None) and not root.exists()
    assert _ys((kept / "fast_lane.ai").read_bytes()) == ([lh.RIDE] * 2 if meanwhile is None else [-0.4] * 2)
