"""A step of a sanction ladder, kept as ONE integer so stored rules and old panels stay valid (app/rulebook.py, the cuts and flag rules):

    1..600       N seconds added to the race result            (panel: 5)
    0            a drive-through (the rule's laps)             (panel: 0, or {3})
    1001..1005   a drive-through with 1..5 laps to serve it    (panel: {3})
    -1..-60      a stop and go of N seconds in the pit lane    (panel: [5], also 0[5])

An offence not served costs the rule's `unserved_s` seconds (cuts: `dt_fixed_s`)."""

STOPGO_MAX_S = 60
DT_LAPS_MAX = 5
TIME_MAX_S = 600


def check_step(v: int) -> int:
    if 0 <= v <= TIME_MAX_S or -STOPGO_MAX_S <= v <= -1 or 1001 <= v <= 1000 + DT_LAPS_MAX:
        return v
    raise ValueError(f"a ladder step is 0-{TIME_MAX_S} (seconds), [1-{STOPGO_MAX_S}] (stop and go) or {{1-{DT_LAPS_MAX}}} (drive-through laps)")


def decode_step(step: int, default_laps: int = 3) -> tuple[str, int]:
    """-> ("time", seconds) | ("dt", laps) | ("stopgo", seconds)."""
    if step < 0:
        return "stopgo", -step
    if step >= 1001:
        return "dt", step - 1000
    if step == 0:
        return "dt", default_laps
    return "time", step


def describe(step: int, laps: int = 3) -> str:
    """The step as the driver reads it: 'drive-through (3 vueltas)', '+5 s', 'stop & go 5 s'."""
    kind, n = decode_step(step, laps)
    return f"drive-through ({n} vueltas)" if kind == "dt" else f"stop & go {n} s" if kind == "stopgo" else f"+{n} s"
