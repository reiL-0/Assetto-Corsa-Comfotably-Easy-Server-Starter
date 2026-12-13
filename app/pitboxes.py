"""Which pit box a driver should have, by where he starts: P1 the box nearest the pit exit, and so on down the lane.

AC gives a car the box of its slot (`AC_PIT_<slot>`), fixed when it connects; the order of the slots has nothing to do with where they are along the lane. `exit_order` ranks the boxes of a layout
from the one nearest the pit exit (the last point of `pit_lane.ai`) and `assign` hands them out in the order of the grid. Pure functions: what carries the result to the cars (the hub state and the
HLH Banners patch of the client) is a later step, see memory pit-box-reassign-client-patch-2026-12-13."""
import math


def exit_order(boxes: dict, lane: list[tuple[float, float]]) -> list[str]:
    """The box slots, nearest the exit first. `boxes` {slot: [x, y, z]} (app/pitentry.boxes_of), `lane` the (x, z) points of the pit lane axis in driving order. A box counts where its nearest point of the
    axis is: a later point is nearer the exit; two boxes beside each other (one each side of the lane) tie, and the lower slot goes first so the answer never depends on dict order."""
    if len(lane) < 2:
        return sorted(boxes, key=int)
    def where(b):   # index of the nearest axis point (the lane is a few hundred points: no need for a projection on the segments)
        return min(range(len(lane)), key=lambda i: (lane[i][0] - b[0]) ** 2 + (lane[i][1] - b[2]) ** 2)
    return sorted(boxes, key=lambda s: (-where(boxes[s]), int(s)))


def assign(grid: list[str], ranked: list[str]) -> dict[str, str]:
    """{driver: box slot}: the first of the grid takes the first box of `ranked`, and so on. A grid longer than the boxes leaves the last ones without (None would hide that: they are simply not in the answer)."""
    return dict(zip(grid, ranked))
