"""Which names ALREADY stored would the strict name rules (app/schemas/servers.py) refuse to save again?

    python3 ops/check_legacy_names.py <manager.db> [--fix]     (opened read-only; nothing is written)

Run it on a COPY of the database before a release that tightens the names: a server or a team that holds an apostrophe, a bracket or a quote
cannot be saved again until somebody renames it. Lists server names, entry-list driver / team names. Exit code 1 when some would be refused.
`--fix` only PRINTS the suggested clean name (symbols dropped), it never edits.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.schemas.servers import _label  # noqa: E402


def clean(v: str) -> str:
    out = "".join(ch for ch in v if (ch.isalnum() and ord(ch) < 0x250) or ch in " -_.,()#+&!")
    out = " ".join(out.strip().lstrip(" -_.,()#+&!").rstrip(" .").split())[:80]
    try:
        return (_label(out) and out) or "MANUAL"
    except ValueError:
        return "MANUAL"   # (nothing usable is left, or a reserved name: somebody picks one)


def _entries(raw) -> list:
    try:
        data = json.loads(raw or "[]")
    except (TypeError, ValueError):
        print(f"(an entry_list that is not JSON was skipped: {str(raw)[:40]!r})")
        return []
    return data if isinstance(data, list) else []


def check(db: Path) -> list[tuple]:
    con = sqlite3.connect(f"file:{quote(str(db))}?mode=ro", uri=True, timeout=5)
    bad = []
    for sid, name, entries in con.execute("select id, name, entry_list from servers"):
        for where, value in [("server", name)] + [(f"entry {i} {k}", e.get(k)) for i, e in enumerate(_entries(entries)) if isinstance(e, dict) for k in ("DRIVERNAME", "TEAM")]:
            if not value:
                continue
            try:
                _label(str(value))
            except ValueError:
                bad.append((sid, where, str(value), clean(str(value))))
    return bad


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    found = check(Path(sys.argv[1]))
    for sid, where, value, fix in found:
        print(f"server {sid}: {where}: {value!r}" + (f"  ->  {fix!r}" if "--fix" in sys.argv else ""))
    print(f"{len(found)} name(s) would be refused")
    sys.exit(1 if found else 0)
