"""The AI lines of an uploaded track are put on the road of its .kn5 (app/lineheight.py), and the pace bot sends the slope."""
import math
import struct

from app import lineheight as lh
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
