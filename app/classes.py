"""Multi-class races (endurance): the live board's classification inside each class, and the team of each slot.

The classes live in the applied session (`Server.session["classes"]`: [{name, models, ballast, restrictor}], fastest class first) and the team of a slot in the entry list
(`Server.entry_list[car_id]["TEAM"]`: acServer's car_id IS the index of the CAR_n section). `decorate` only ADDS fields to the ACSM-shaped leaderboard (`Class`,
`ClassPosition`, `TeamName`) and a top-level `Classes`: the overall `Position` and every consumer of the general table stay as they were."""
from __future__ import annotations


def _rank_key(e: dict) -> tuple[int, int]:
    """Race: the overall place. Practice / qualifying (no place): the best lap, the quickest first; a car with neither is last."""
    if e.get("Position"):
        return (0, e["Position"])
    best = min((c.get("BestLap") or 0 for c in (e.get("Cars") or {}).values()), default=0)
    return (1, best) if best else (2, 0)


def decorate(lb: dict, classes: list[dict] | None, entry_list: list[dict] | None) -> dict:
    """Adds `Class` / `ClassPosition` to each driver of `lb` (when the session has classes) and the slot's team to `TeamName`; returns `lb`."""
    of_model = {m: c["name"] for c in classes or () for m in c.get("models", ())}
    if classes:
        lb["Classes"] = [{"name": c["name"], "models": list(c.get("models", ()))} for c in classes]
    teams = {i: (e.get("TEAM") or "") for i, e in enumerate(entry_list or ())}
    rows = [e for k in ("ConnectedDrivers", "DisconnectedDrivers") for e in lb.get(k, ())]
    for e in rows:
        info = e["CarInfo"]
        if not info.get("TeamName") and teams.get(info.get("CarID")):
            info["TeamName"] = teams[info["CarID"]]
        if info.get("CarModel") in of_model:
            e["Class"] = of_model[info["CarModel"]]
    for name in set(of_model.values()):
        mine = sorted((e for e in rows if e.get("Class") == name), key=_rank_key)
        for i, e in enumerate(mine):
            if _rank_key(e)[0] < 2:   # nobody has a place in a class before a lap
                e["ClassPosition"] = i + 1
    return lb
