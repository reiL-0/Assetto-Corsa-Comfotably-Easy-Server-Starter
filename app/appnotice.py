"""«There is a new HLH Banners» in a driver's private chat. The hub says which version the driver runs (`HLHAPP:<version>`); the newest is the latest GitHub release.

The release is read by a daemon thread at most every `AGE` s (one at a time), warmed when a car loads, so the UDP loop never waits for GitHub. The link is built here from the fixed repository and a
tag that is only digits and dots: nothing else of GitHub's answer reaches the chat.
"""

import json
import logging
import re
import threading
import time
import urllib.request

log = logging.getLogger("acmanager.appnotice")

WORD = "HLHAPP:"
REPO = "https://github.com/reiL-0/HLH-Banners"
API = "https://api.github.com/repos/reiL-0/HLH-Banners/releases/latest"
AGE, AGAIN = 3600.0, 600.0   # s between two reads of GitHub, and between two notices to one driver
_TAG = re.compile(r"v?(\d{1,4}(?:\.\d{1,4}){0,3})")

_latest, _read_at, _busy, _told = None, float("-inf"), threading.Lock(), {}


def _version(text: str) -> tuple[int, ...] | None:
    m = _TAG.fullmatch(text.strip())
    return tuple(int(x) for x in m[1].split(".")) if m else None


def _read() -> None:
    global _latest
    try:
        req = urllib.request.Request(API, headers={"User-Agent": "hlh-manager", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            tag = str(json.loads(r.read(200_000))["tag_name"])
        if _version(tag):
            _latest = tag
    except (OSError, ValueError, KeyError, TypeError) as e:   # (the last tag read stays)
        log.warning("latest HLH Banners release not read: %s", e)
    finally:
        _busy.release()


def refresh() -> None:
    global _read_at
    if time.monotonic() - _read_at >= AGE and _busy.acquire(blocking=False):
        _read_at = time.monotonic()
        threading.Thread(target=_read, daemon=True).start()


def notice(driver: str, said: str) -> list[str]:
    """The chat lines for a driver who runs version `said`; none when it is current, unknown, or he was told a moment ago."""
    refresh()
    have, tag = _version(said), _latest
    new = _version(tag) if tag else None
    now = time.monotonic()
    if not have or not new or new <= have or now - _told.get(driver, float("-inf")) < AGAIN:
        return []
    _told[driver] = now   # ponytail: one entry per driver ever seen since the start; a few bytes each
    link, name = f"{REPO}/releases/tag/{tag}", tag.lstrip("v")
    return [f"HLH Banners {name} ya está disponible: {link}", f"HLH Banners {name} is out: {link}"]
