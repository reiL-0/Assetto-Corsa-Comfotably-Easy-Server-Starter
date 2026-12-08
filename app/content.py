"""Content indexer: cars/tracks under data/content, checksums, entry-list
building, and zip-based upload/download for content and skins."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import tempfile
import threading
import zipfile
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from app import acd, carfamilies, catalog, download, integrity, metrics, unpack, uploadguard
from app.auth import require
from app.config import settings
from app.live.tracklen import DETECTED_KEY, OVALS_KEY, _setting, oval_auto, oval_key, oval_known, update_oval_row

router = APIRouter(prefix="/content", tags=["content"])


def _safe(name: str) -> str:
    """A path segment, not a path: rejects traversal / separators."""
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        raise HTTPException(400, f"invalid name: {name!r}")
    return name


def _content_dir() -> Path:
    """The acServer's own `content/` when a binary is configured (what a server reads is what gets uploaded);
    otherwise a private library under the data dir."""
    ac = settings.acserver_dir()
    d = ac / "content" if ac else Path(settings.data_dir) / "content"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _scratch() -> Path:
    """Work area for unpacking: on disk (Debian's /tmp is RAM) and on the same filesystem as the data."""
    d = Path(settings.data_dir) / "scratch"
    d.mkdir(parents=True, exist_ok=True)
    return d


def inbox_dir() -> Path:
    """Drop big archives here (scp/sftp) and import them by name: Cloudflare caps request bodies at 100 MB."""
    d = Path(settings.data_dir) / "inbox"
    d.mkdir(parents=True, exist_ok=True)
    return d


def setups_dir() -> Path:
    """Fixed setups, one `<name>.ini` each: acServer opens `setups/<FIXED_SETUP>` (the value WITH «.ini», checked against the real binary) from its working directory (every instance links this folder)."""
    ac = settings.acserver_dir()
    d = ac / "setups" if ac else Path(settings.data_dir) / "setups"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _cars_dir() -> Path:
    d = _content_dir() / "cars"
    d.mkdir(exist_ok=True)
    return d


def _tracks_dir() -> Path:
    d = _content_dir() / "tracks"
    d.mkdir(exist_ok=True)
    return d


def _read_json(p: Path) -> dict:
    try:
        raw = p.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", errors="replace")   # Kunos files saved as Windows-1252 (ks_nordschleife's "°"): one of them 500'd the whole track list
        return json.loads(text)
    except (OSError, ValueError):
        return {}


LIVERY = "livery.png"   # the skin's small logo (what the game's skin picker draws): the only file of a skin besides ui_skin.json that the server keeps
MAX_LIVERY, MAX_DIM = 64 * 1024, 1024
PNG_SIG = b"\x89PNG\r\n\x1a\n"
PNG_END = bytes.fromhex("0000000049454e44ae426082")


def _livery_ver(f: Path) -> str:
    """«mtime-size» of a stored logo, "" if there is none (or it is a link: never followed)."""
    try:
        st = f.lstat()
    except OSError:
        return ""
    return f"{st.st_mtime_ns}-{st.st_size}" if f.is_file() and not f.is_symlink() else ""


def _valid_livery(f: Path) -> bytes | None:
    """The bytes of an archive's logo if it is a real, small PNG (signature, an IHDR first, sides 1..MAX_DIM), else None. The file is read, never trusted by name or size alone."""
    try:
        if f.is_symlink() or not f.is_file() or f.stat().st_size > MAX_LIVERY:
            return None
        with f.open("rb") as fh:
            data = fh.read(MAX_LIVERY + 1)
    except OSError:
        return None
    if len(data) > MAX_LIVERY or len(data) < 33 or data[:8] != PNG_SIG or data[12:16] != b"IHDR" or data[-12:] != PNG_END:   # (and the closing IEND: a cut-off file is not a logo)
        return None
    w, h = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    return data if 1 <= w <= MAX_DIM and 1 <= h <= MAX_DIM else None


def list_cars() -> list[dict]:
    cars = []
    for d in sorted(_cars_dir().iterdir()):
        if not d.is_dir():
            continue
        ui = _read_json(d / "ui" / "ui_car.json")
        skins_dir = d / "skins"
        skins = sorted(p.name for p in skins_dir.iterdir() if p.is_dir()) if skins_dir.is_dir() else []
        liveries = {s: v for s in skins if (v := _livery_ver(skins_dir / s / LIVERY))}   # skin -> version (changes when the logo does: the page puts it in the image URL)
        cars.append(
            {
                "car": d.name,
                "usable": (d / "data.acd").is_file(),  # what acServer loads; folders without it are leftovers
                "name": ui.get("name"),
                "brand": ui.get("brand"),
                "class": ui.get("class"),
                "tags": ui.get("tags", []),
                "skins": skins,
                "liveries": liveries,
            }
        )
    return cars


_FOLDER = re.compile(r"^(?!.*\.\.)\w[\w .\-]*(?<! )\Z")   # one folder name: no separators, no "..", nothing hidden


def pitboxes(track: str, config: str = "") -> int | None:
    """The pit boxes (= most cars) a track layout holds, from its own ui_track.json («pitboxes», a string in the game's files); None when it does not say or it is not a positive whole number."""
    if not _FOLDER.match(track) or (config and not _FOLDER.match(config)):
        return None
    ui = _tracks_dir() / track / "ui"
    meta = _read_json((ui / config if config else ui) / "ui_track.json")
    try:
        n = int(str(meta.get("pitboxes")).strip()) if isinstance(meta, dict) else 0   # (valid JSON is not always an object)
    except ValueError:
        return None
    return n if n > 0 else None


def list_tracks() -> list[dict]:
    from app import pitentry   # (late, like the upload code below: the lines kept for the pace bot)
    tracks = []
    for d in sorted(_tracks_dir().iterdir()):
        if not d.is_dir():
            continue
        ui_dir = d / "ui"
        configs = []
        top = ui_dir / "ui_track.json"
        if top.exists():
            configs.append({"config": None, **_read_json(top)})
        if ui_dir.is_dir():
            for sub in sorted(ui_dir.iterdir()):
                layout_json = sub / "ui_track.json"
                if sub.is_dir() and layout_json.exists():
                    configs.append({"config": sub.name, **_read_json(layout_json)})
        # Server packs have no ui/: a layout is a folder with its own data/surfaces.ini (map-only folders are not).
        known = {c["config"] for c in configs}
        for sub in sorted(d.iterdir()):
            if sub.is_dir() and sub.name not in known and (sub / "data" / "surfaces.ini").is_file():
                configs.append({"config": sub.name})
        layouts = [c for c in configs if c["config"] and (d / c["config"] / "data" / "surfaces.ini").is_file()]
        base = (d / "data" / "surfaces.ini").is_file()  # the track itself (no layout) can be raced
        said, seen = _oval_overrides(OVALS_KEY), _oval_overrides(DETECTED_KEY)
        for c in configs:
            c.update(_oval_fields(d, c["config"], said, seen))
            c["pitboxes"] = pitboxes(d.name, c["config"] or "")   # the panel shows it and the entry list may not exceed it
            c["ai_lines"] = pitentry.bot_ready(d.name, c["config"] or "")   # (AI lines AND pit boxes: the admin panel does not offer the bot without both)
        # (a track with only its base layout, or the base of one that has layouts, has no entry in `configs` unless it has a ui_track.json: its «oval» check lives here)
        tracks.append({"track": d.name, "configs": configs, "base": base, "usable": base or bool(layouts), "base_oval": _oval_fields(d, None, said, seen) if base else None, "base_ai_lines": pitentry.bot_ready(d.name, "")})
    return tracks


def _oval_fields(d: Path, config: str | None, said: dict, seen: dict) -> dict:
    """oval_auto: what its tags say (true | false | null: none); oval_detected: what the laps of cars showed (true | false | null); oval: what counts (the admin's word, else the tags, else the laps)."""
    key = oval_key(d.name, config)
    auto = oval_auto(d, config)
    return {"oval_auto": auto, "oval_detected": seen.get(key), "oval": bool(said[key] if isinstance(said.get(key), bool) else auto if auto is not None else seen.get(key))}


def _oval_overrides(key: str) -> dict:
    return _setting(key)   # (guarded: the catalog does not depend on the database being there)


def _sha1(p: Path) -> str | None:
    if not p.is_file():
        return None
    return hashlib.sha1(p.read_bytes()).hexdigest()


def car_checksum(car: str) -> dict:
    return {"data_acd": _sha1(_cars_dir() / car / "data.acd")}


def track_checksum(track: str, config: str | None) -> dict:
    base = _tracks_dir() / track
    models_name = f"models_{config}.ini" if config else "models.ini"
    return {
        "surfaces_ini": _sha1(base / "data" / "surfaces.ini"),
        "models_ini": _sha1(base / models_name),
    }


class EntryListRow(BaseModel):
    car: str
    skin: str = ""


def build_entry_list(rows: list[EntryListRow]) -> list[dict]:
    out = []
    for row in rows:
        car, skin = _safe(row.car), (_safe(row.skin) if row.skin else "")
        car_dir = _cars_dir() / car
        if not car_dir.is_dir():
            raise HTTPException(404, f"car not found: {car}")
        if skin and not (car_dir / "skins" / skin).is_dir():
            raise HTTPException(404, f"skin not found: {car}/{skin}")
        out.append({"MODEL": car, "SKIN": skin})
    return out


def _zip_response(d: Path, filename: str) -> FileResponse:
    if not d.is_dir():
        raise HTTPException(404, "not found")
    tmp_dir = Path(tempfile.mkdtemp())
    tmp = tmp_dir / filename
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in d.rglob("*"):
            if f.is_file():
                zf.write(f, f.relative_to(d.parent))
    return FileResponse(
        tmp, filename=filename, background=BackgroundTask(shutil.rmtree, tmp_dir, ignore_errors=True)
    )


class Installed(str):
    """The name of what was installed; `.kind` is where it really went («car»/«track», or "" for skins) and `.note` says so when that is not what was asked."""

    kind: str = ""
    note: str = ""
    layouts: list = []   # per layout of an uploaded track: what it brought (pitentry.report)
    items: list = []     # a pack of several: [{kind, name, note?, layouts?}] of what was installed
    failed: list = []    # ...and [{name, error}] of what was not (the rest still went in)


def _extract(archive: Path, dest_parent: Path, pack: bool = False, source_url: str = "", auto: bool = False) -> str:
    """Unpacks a .zip (one top-level folder = the content's name; no .rar, no loose files) into `dest_parent`. Returns that name.
    Extracts to a scratch dir first and only moves it in after checking every entry stayed inside it (and the size limits of app/uploadguard.py).
    `pack`: keep only what acServer reads (a car's `data`, a track's `surfaces.ini`/`models.ini`…), not the 3D models and textures. Cars and tracks are cut down always: `pack` is kept only so older clients that send it still work.
    `source_url`: the modder's page for the «Descargar» button (without it the content has no button).
    `settings.upload_permissive` (the league's own panel): any archive format, the car/track folder may sit anywhere inside and the kind is detected from it; `auto` = the uploader did not say what it is."""
    in_content = dest_parent in (_cars_dir(), _tracks_dir())
    permissive = settings.upload_permissive and in_content                                       # any archive format (bsdtar) and everything below
    detect = (settings.upload_permissive or settings.upload_autodetect) and in_content           # the folder anywhere inside, and car-or-track from what it holds (formats stay as they are)
    with archive.open("rb") as fh:
        magic = fh.read(512)   # a plain .tar only shows «ustar» at byte 257
    scratch = Path(tempfile.mkdtemp(dir=_scratch()))
    try:
        fmt = unpack.archive_format(magic)
        if fmt == "zip":
            with zipfile.ZipFile(archive) as zf:
                uploadguard.check_zip(zf)   # cheap early refusal from the headers (names, count, sizes, ratios); the real limits are enforced while unpacking
        elif not (fmt and permissive):   # other formats are listed by the child, which counts what it really writes
            raise HTTPException(400, unpack.NOT_ARCHIVE if permissive else unpack.NOT_ZIP)
        try:
            unpack.run_sandboxed(archive, scratch, permissive=permissive)   # in a limited child process with a byte counter and a timeout (app/unpack.py)
        except OSError as e:
            raise HTTPException(507, str(e)) from e
        uploadguard.check_tree(scratch)   # last look at what really landed
        for f in scratch.rglob("*"):  # no symlinks, nothing outside the scratch dir
            if f.is_symlink() or scratch.resolve() not in f.resolve().parents:
                raise HTTPException(400, f"unsafe archive entry: {f.relative_to(scratch)}")
        asked = None if dest_parent not in (_cars_dir(), _tracks_dir()) or auto else "car" if dest_parent == _cars_dir() else "track"
        if detect:
            roots = uploadguard.find_content_roots(scratch, asked)
        else:
            tops = [p for p in scratch.iterdir()]
            if len(tops) != 1 or not tops[0].is_dir():
                raise HTTPException(400, "the .zip must hold exactly one folder at its root (the car's or track's name) and nothing loose beside it")
            roots = [(tops[0], uploadguard.detect_kind(tops[0]))]
        if len(roots) == 1:   # one car or track: exactly as it always was (a refusal is the upload's error)
            top, found = roots[0]
            if detect and not found:
                raise uploadguard.unclear(top)
            try:
                return _install_one(top, found, asked, dest_parent, source_url)
            finally:
                from app import storage
                storage.forget()   # what is on disk changed: the space card and the quota check count again
        # A pack of several (the owner's decision 2026-11-26: what can be installed is, the rest is reported): one by one, each with all the checks of a single upload
        items, failed, seen = [], [], set()
        try:
            for top, found in roots:
                try:
                    name = _safe(top.name)   # (a name that cannot be a folder fails alone, like any other refusal)
                    if not found:
                        raise uploadguard.unclear(top)
                    if (found, name.lower()) in seen:   # (a car and a track may share a name: they go to different folders)
                        raise uploadguard.Rejected("the pack holds two folders with this name: only the first was installed")
                    one = _install_one(top, found, asked, dest_parent, source_url)
                    seen.add((found, name.lower()))   # (reserved only once installed: if the first one failed, the next may still go in)
                    items.append({"kind": one.kind or found, "name": str(one)} | ({"note": one.note} if one.note else {}) | ({"layouts": one.layouts} if one.layouts else {}))
                except (HTTPException, uploadguard.Rejected, OSError) as e:   # (blocked by a rights claim, no room left in the plan, unclear, a duplicate…: this one is not installed, the rest go on)
                    failed.append({"name": top.name, "error": str(e.detail if isinstance(e, HTTPException) else e)})
        finally:
            from app import storage
            storage.forget()
        if not items:
            raise HTTPException(400, "nothing in the pack could be installed: " + "; ".join(f"{f['name']}: {f['error']}" for f in failed))
        kinds = {i["kind"] for i in items}
        res = Installed(", ".join(i["name"] for i in items))
        res.kind = kinds.pop() if len(kinds) == 1 else ""   # (cars and tracks together: no single kind)
        res.items, res.failed = items, failed
        res.note = f"{len(failed)} of {len(roots)} not installed" if failed else ""
        return res
    except uploadguard.Rejected as e:
        raise HTTPException(400, str(e)) from e
    finally:
        shutil.rmtree(scratch, ignore_errors=True)




def _install_one(top: Path, found: str | None, asked: str | None, dest_parent: Path, source_url: str) -> "Installed":
    """Installs ONE unpacked car or track folder (`top`, of kind `found`) into its content folder: cut down to the server pack, checked against rights claims and the plan's
    space under the catalog lock, copied, sealed and recorded. Raises HTTPException / uploadguard.Rejected when that one cannot be installed."""
    rstage = None  # what app/lineheight.py needs to put the lines on the road, after the install
    stage = None   # the pace bot's copy of the track's AI lines: made before the cut, kept only if the track is installed
    kstage = None  # the .kn5 of layouts without a good map.png, copied before the cut: drawn into a map after the install (app/kn5map.py)
    layouts = []
    boxes = {}     # the pit boxes of each layout, read from the .kn5 before the cut (pitentry.boxes_of)
    try:
        root = _safe(top.name)
        note = ""
        if dest_parent in (_cars_dir(), _tracks_dir()) and found and found != asked:   # a car sent as a track (or the other way round) goes where it belongs
            dest_parent = _cars_dir() if found == "car" else _tracks_dir()
            note = f"looked like a {found}, not a {asked}: installed as a {found}" if asked else ""
        full_digest = ""
        if dest_parent in (_cars_dir(), _tracks_dir()):   # cars and tracks are ALWAYS cut down to the server pack (a track keeps its map.png/map.ini for the live map)
            full_digest = catalog.digest_dir(top)[0]   # hash of the WHOLE upload: a rights claim blocked that one, and cutting the pack down must not let it back in
            catalog.check_not_blocked(full_digest)
            if dest_parent == _tracks_dir():
                try:
                    from app import pitentry
                    pitentry.write_all(top)   # (before the cut: `ai/` does not stay on the server, the pit entry worked out from it does: in the manager's data folder, never in the track)
                    stage = Path(tempfile.mkdtemp(dir=_scratch()))
                    pitentry.stage_lines(top, stage)
                    from app import lineheight
                    rstage = lineheight.set_aside(top, stage, _scratch())   # (before the cut: the road of the .kn5 is read after the install)
                    boxes = pitentry.boxes_of(top)   # (before the cut)
                    layouts = pitentry.report(top)   # (last: a failure here must not skip the entry or the lines)
                except Exception:
                    import logging
                    logging.getLogger("acmanager.content").exception("pit entry of an uploaded track could not be worked out; the upload goes on")
                try:
                    from app import kn5map
                    kn5map.cleanup(_scratch())
                    kstage = Path(tempfile.mkdtemp(prefix="kn5-", dir=_scratch()))
                    if not kn5map.stage(top, kstage):   # (before the cut)
                        shutil.rmtree(kstage, ignore_errors=True)
                        kstage = None
                except Exception:
                    import logging
                    logging.getLogger("acmanager.content").exception("the .kn5 of an uploaded track could not be set aside for its map; the upload goes on")
            uploadguard.prune(top, "car" if dest_parent == _cars_dir() else "track")
            if dest_parent == _cars_dir():
                acd.pack_folder(top)   # loose `data/` (a car straight from Content Manager's editor) -> data.acd, the key is the installed folder name
        cataloged = dest_parent in (_cars_dir(), _tracks_dir())   # not skins: the checksums cover only physics and track files
        kind = "car" if dest_parent == _cars_dir() else "track"
        with catalog.mutation_lock:   # ponytail: held during copytree/digest (one process, runs in the threadpool); uploads and scans queue up. Staging dir + short swap under the lock if that hurts
            if cataloged:
                digest, size, nfiles = catalog.digest_dir(top)
                from app import storage
                storage.check_install(size, dest_parent / root)   # the size AFTER cutting it down to the server pack, from a fresh count: a small archive cannot expand past the plan (a replaced folder counts only its difference)
                if full_digest:
                    catalog.check_not_blocked(full_digest)   # again under the lock: a claim may have landed while the upload was cut down or waited
                catalog.check_not_blocked(digest)   # removed after a rights claim: refused before anything is copied
                if kind == "track":   # ...also one blocked while the server pack kept no .kn5
                    catalog.check_not_blocked(catalog.digest_dir(top, root_models=False)[0])
            dest_parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(top, dest_parent / root, dirs_exist_ok=True)
            if kind == "track":   # a new version brings its own models: acServer would go on demanding a stale one from every driver. An upload with NO .kn5 is a partial one: the models stay
                models = {p.name for p in top.glob("*") if p.suffix.lower() == ".kn5"}
                for old in (dest_parent / root).glob("*"):
                    if models and old.suffix.lower() == ".kn5" and old.name not in models:
                        old.unlink()
            if kind == "car" and (top / "data.acd").is_file():   # a new version of the physics replaces the old one: no stale loose `data/` beside the new data.acd (after the copy, so a failed copy never leaves a car without physics); skins still merge
                shutil.rmtree(dest_parent / root / "data", ignore_errors=True)
            if dest_parent == _tracks_dir():
                from app import lineheight
                lineheight.forget(root)
            if stage is not None:
                try:
                    from app import pitentry
                    pitentry.commit_lines(stage, root)   # (the track is installed: now the lines of the pace bot are the new ones)
                    pitentry.commit_boxes(boxes, root)
                    if rstage is not None:
                        from app import lineheight
                        lineheight.start(rstage, root)   # (in the background; the folder is deleted when it ends)
                        rstage = None
                except Exception:
                    import logging
                    logging.getLogger("acmanager.content").exception("the pace lines of an uploaded track could not be kept; the upload goes on")
            if dest_parent == _tracks_dir():
                from app import kn5map
                kn5map.forget(root)   # (the maps drawn for the old upload go: the new pack's own map.png, or the one drawn from it, takes their place)
            res = Installed(root)
            res.layouts = layouts
            if cataloged:
                res.kind = kind
                integrity.seal_installed(kind, root)
                catalog.record_upload(kind, root, digest, size, nfiles, catalog.LEAGUE, "upload", source_url)
        res.note = note
        if kstage is not None:
            from app import kn5map
            kn5map.start(kstage, root)   # (in the background: the upload answers now; the stage and its .kn5 are deleted when the drawing ends)
            kstage = None
        return res
    finally:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)
        if rstage is not None:
            shutil.rmtree(rstage, ignore_errors=True)
        if kstage is not None:   # (the install failed: nothing to draw)
            shutil.rmtree(kstage, ignore_errors=True)


def _room(extra: int = 0) -> None:
    from app import storage   # (late: storage asks this module for the folders)
    storage.check_room(extra)


async def _unzip_upload(file: UploadFile, dest_parent: Path, pack: bool = False, source_url: str = "", official: bool = False) -> str:
    """Streams an uploaded archive to disk (tracks are hundreds of MB) and unpacks it. Stops as soon as the plan's space would be exceeded (each part is checked against what is installed and what
    the uploads in progress have already written)."""
    with tempfile.NamedTemporaryFile(suffix=".upload", dir=_scratch(), delete=False) as tmp:
        try:
            while chunk := await file.read(1 << 20):
                await run_in_threadpool(_room, len(chunk))
                tmp.write(chunk)
        except BaseException:
            Path(tmp.name).unlink(missing_ok=True)
            raise
    try:
        return await run_in_threadpool(_extract, Path(tmp.name), dest_parent, pack, catalog.check_source(source_url, official))
    finally:
        Path(tmp.name).unlink(missing_ok=True)


# --- routes ------------------------------------------------------------------

@router.get("/cars")
def get_cars() -> list[dict]:
    return list_cars()


@router.get("/car-families")
def get_car_families() -> dict:
    """{id: {name, variants: {label: folder}, skins: [...]}}: what the pickers show (skins are those of the first variant: an upload gives every variant the same)."""
    cars = {c["car"]: c for c in list_cars()}
    return {fid: {**f, "skins": cars.get(next(iter(f["variants"].values())), {}).get("skins", [])} for fid, f in carfamilies.load().items()}


@router.put("/car-families", dependencies=[Depends(require("admin"))])
def put_car_families(body: dict) -> dict:
    carfamilies.save(body, _cars_dir())
    return get_car_families()


@router.get("/cars/{car}/checksum")
def get_car_checksum(car: str) -> dict:
    return car_checksum(_safe(car))


@router.get("/cars/{car}.zip")
def download_car(car: str) -> FileResponse:
    return _zip_response(_cars_dir() / _safe(car), f"{car}.zip")


def _installed(name: str, asked: str) -> dict:
    """The upload answer: {asked: name}, or {actual kind: name, "note": ...} when the content was installed as the other kind."""
    kind = getattr(name, "kind", "") or ("pack" if getattr(name, "items", None) else asked)   # (cars and tracks together: «pack», never the kind that was asked)
    return ({kind: str(name)} | ({"note": name.note} if getattr(name, "note", "") else {}) | ({"layouts": name.layouts} if getattr(name, "layouts", None) else {})
            | ({"items": name.items, "failed": name.failed} if getattr(name, "items", None) else {}))   # (a pack of several)


@router.post("/cars", status_code=201)
async def upload_car(file: UploadFile, pack: bool = False, source_url: str = "", source_official: bool = False) -> dict:
    return _installed(await _unzip_upload(file, _cars_dir(), pack, source_url, source_official), "car")


def _skin_folder(name: str) -> str:
    from app.schemas.servers import _folder_name
    try:
        return _folder_name(name) or _safe(name)
    except ValueError as e:
        raise HTTPException(400, f"invalid name: {name!r}") from e


def _find_skins(base: Path, car: str | None) -> list[tuple[str, Path]]:
    """[(car, skin folder)] inside an unpacked archive. The skins are the folders under a `skins` folder (the car is the one above it, or `car`),
    else the folders that hold a ui_skin.json, else the folders at the top. Ignores hidden and __MACOSX folders."""
    def dirs(d: Path) -> list[Path]:
        return sorted(p for p in d.iterdir() if p.is_dir() and not p.name.startswith((".", "__MACOSX")))
    out, queue = [], [base]
    while queue:
        d = queue.pop(0)
        if d.name.lower() == "skins" and d != base:
            out += [(d.parent.name if d.parent != base else car, s) for s in dirs(d)]
            continue
        queue += dirs(d)
    if not out:
        found = [p for p in sorted(base.rglob("ui_skin.json")) if p.is_file() and p.parent != base   # one loose at the root has no folder to name the skin by
                 and not any(x.name.startswith((".", "__MACOSX")) for x in p.relative_to(base).parents)]
        tops = {p.parent for p in found if not any(q in p.parent.parents for q in {x.parent for x in found})}
        out = [(car, s) for s in sorted(tops)] or [(car, s) for s in dirs(base)]
    return out


def _install_skins(archive: Path, car: str | None) -> dict:
    """The server only needs a skin's folder name (it goes into the entry list), its ui_skin.json and its livery.png (the logo of the assign window): whatever the archive holds, nothing else is kept
    (textures live on the players' PCs, shared by link). Returns {car, skins: ["car/skin", ...]}."""
    permissive = settings.upload_permissive
    with archive.open("rb") as fh:
        fmt = unpack.archive_format(fh.read(512))
    if fmt != "zip" and not (fmt and permissive):
        raise HTTPException(400, unpack.NOT_ARCHIVE if permissive else unpack.NOT_ZIP)
    scratch = Path(tempfile.mkdtemp(dir=_scratch()))
    try:
        try:
            unpack.run_sandboxed(archive, scratch, permissive=permissive)
        except OSError as e:
            raise HTTPException(507, str(e)) from e
        uploadguard.check_tree(scratch)
        for f in scratch.rglob("*"):
            if f.is_symlink() or scratch.resolve() not in f.resolve().parents:
                raise HTTPException(400, f"unsafe archive entry: {f.relative_to(scratch)}")
        given = _skin_folder(car) if car else None
        found = _find_skins(scratch, given)
        if not found:
            raise HTTPException(400, "no skin folders found in the archive")
        plan, seen = [], set()
        for owner, src in found:
            owner = _skin_folder(owner) if owner else None
            named = owner
            if owner not in (None, given) and not (_cars_dir() / owner).is_dir() and not carfamilies.folders(owner):   # the folder above `skins` was not a car we have: the car the uploader named
                owner = given
            if not owner:
                raise HTTPException(400, (f"car not installed: {named}; " if named else "") + "say which car these skins are for (the archive does not name it)")
            name = _skin_folder(src.name)
            for target in carfamilies.folders(owner) or [owner]:   # a car FAMILY: the skin goes into every variant's folder
                if not (_cars_dir() / target).is_dir():
                    raise HTTPException(400, f"car not installed: {target}")
                if (target, name) in seen:
                    raise HTTPException(400, f"the skin {target}/{name} appears twice in the archive")
                seen.add((target, name))
                plan.append((target, name, src))
        for owner, name, src in plan:
            dest = _cars_dir() / owner / "skins" / name
            dest.mkdir(parents=True, exist_ok=True)
            if (src / "ui_skin.json").is_file():
                shutil.copyfile(src / "ui_skin.json", dest / "ui_skin.json")
            logo = next((p for p in src.iterdir() if p.name.lower() == LIVERY), None)   # (Livery.PNG, livery.png...)
            data = _valid_livery(logo) if logo else None
            target = dest / LIVERY
            if data:
                tmp = dest / (LIVERY + ".new")
                tmp.write_bytes(data)
                os.replace(tmp, target)   # fresh bytes under OUR name, never a path from the archive
            elif target.is_file() or target.is_symlink():
                target.unlink()   # the pack replaces the skin: an old logo must not outlive a skin that has none (or a bad one)
        return {"car": plan[0][0], "skins": [f"{o}/{n}" for o, n, _ in plan]}
    except uploadguard.Rejected as e:
        raise HTTPException(400, str(e)) from e
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


@router.post("/cars/{car}/skins", status_code=201)
async def upload_skin(car: str, file: UploadFile) -> dict:
    with tempfile.NamedTemporaryFile(suffix=".upload", dir=_scratch(), delete=False) as tmp:
        while chunk := await file.read(1 << 20):
            tmp.write(chunk)
    try:
        res = await run_in_threadpool(_install_skins, Path(tmp.name), _safe(car))
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return {**res, "skin": res["skins"][0].split("/", 1)[1]}   # `skin`: the first, for older clients


@router.get("/cars/{car}/skins/{skin}/livery.png")
def skin_livery(car: str, skin: str) -> FileResponse:
    f = _cars_dir() / _safe(car) / "skins" / _skin_folder(skin) / LIVERY
    if not _livery_ver(f) or _valid_livery(f) is None:   # (a whole-car upload keeps its files as they came: what is served is checked here too)
        raise HTTPException(404, "no logo for this skin")
    return FileResponse(f, media_type="image/png", headers={"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'", "Cache-Control": "private, max-age=86400"})


@router.get("/cars/{car}/skins/{skin}.zip")
def download_skin(car: str, skin: str) -> FileResponse:
    return _zip_response(_cars_dir() / _safe(car) / "skins" / _safe(skin), f"{skin}.zip")


@router.get("/tracks")
def get_tracks() -> list[dict]:
    return list_tracks()


class OvalIn(BaseModel):
    oval: bool | None   # true / false = the admin's word for this layout; null = back to what its tags say


@router.put("/tracks/{track}/oval", dependencies=[Depends(require("admin"))])
def set_track_oval(track: str, body: OvalIn, config: str | None = None) -> dict:
    """The «oval» check of the catalog, per LAYOUT (Daytona has road, half-course and oval layouts): on an oval the danger warning is off, on a road layout it works (with NASCAR rules or without)."""
    track, config = _safe(track), (_safe(config) if config else None)
    update_oval_row(OVALS_KEY, track, config, body.oval)
    known = oval_known(track, config)   # (what counts now: the admin's word, else its tags, else the laps seen before)
    from app import supervisor
    for inst in supervisor.live():   # a race being run does not wait for its next session: the admin's word reaches it now
        s = inst.acsp.session or {}
        if s.get("track") == track and (s.get("track_config") or None) == config:
            inst.acsp.set_oval(known)
    return {"track": track, "config": config, "oval": body.oval}


@router.get("/tracks/{track}/checksum")
def get_track_checksum(track: str, config: str | None = None) -> dict:
    return track_checksum(_safe(track), _safe(config) if config else None)


@router.get("/tracks/{track}.zip")
def download_track(track: str) -> FileResponse:
    return _zip_response(_tracks_dir() / _safe(track), f"{track}.zip")


# --- chunked uploads (the browser sends parts under Cloudflare's 100 MB request cap) ------------------------
# ponytail: registry in memory, single process (like the supervisor); a restart forgets unfinished uploads.
MAX_UPLOAD = 6 * 1024**3
_uploads: dict[str, dict] = {}


class UploadIn(BaseModel):
    kind: Literal["track", "car", "skin"] | None = None   # None = detect it from the archive (only when settings.upload_permissive or upload_autodetect); "skin" = skins for `car`, kept as folder names + ui_skin.json
    car: str = Field(default="", max_length=80)   # the car model the skins are for (only with kind "skin", when the archive does not say)
    pack: bool = False   # keep only what acServer reads (app/uploadguard.py)
    source_url: str = ""   # the modder's page («Descargar» button); without it the content has no button
    source_official: bool = False


def _need_kind(kind: str | None) -> None:
    if kind is None and not (settings.upload_permissive or settings.upload_autodetect):
        raise HTTPException(422, "say whether it is a car or a track (kind)")


def _upload(uid: str) -> dict:
    u = _uploads.get(uid)
    if not u:
        raise HTTPException(404, "unknown upload")
    return u


@router.post("/uploads", status_code=201)
def upload_start(body: UploadIn) -> dict:
    _need_kind(body.kind)
    _room(0)
    if body.car:
        _skin_folder(body.car)
    uid = secrets.token_hex(8)
    path = _scratch() / f"upload-{uid}"
    path.write_bytes(b"")
    _uploads[uid] = {"path": path, "kind": body.kind or "", "requested_kind": body.kind, "car": body.car, "pack": body.pack, "source": catalog.check_source(body.source_url, body.source_official), "size": 0, "state": "uploading", "result": None, "error": None}
    return {"id": uid}


@router.put("/uploads/{uid}")
async def upload_chunk(uid: str, offset: int, request: Request) -> dict:
    """Append the next part. `offset` must equal what the server already has (409 tells the client where to resume)."""
    u = _upload(uid)
    if u["state"] != "uploading":
        raise HTTPException(409, "upload is no longer accepting data")
    if offset != u["size"]:
        raise HTTPException(409, f"expected offset {u['size']}")
    data = await request.body()
    if u["size"] + len(data) > MAX_UPLOAD:
        raise HTTPException(413, "archive too large")
    await run_in_threadpool(_room, len(data))   # (the plan's space: the upload is stopped where this part would go past it)
    with u["path"].open("ab") as fh:
        fh.write(data)
    u["size"] += len(data)
    return {"size": u["size"]}


def _finish(uid: str) -> None:
    """Runs in its own thread: it must outlive the request that started it."""
    u = _uploads[uid]
    dest = _cars_dir() if u["requested_kind"] == "car" else _tracks_dir()   # no kind: the folder found inside decides where it goes
    try:
        if u["requested_kind"] == "skin":
            res = _install_skins(u["path"], u.get("car") or None)
            u["result"], u["note"], u["kind"] = ", ".join(res["skins"]), "", "skin"
        else:
            res = _extract(u["path"], dest, u.get("pack", False), u.get("source", ""), auto=u["requested_kind"] is None)
            u["result"], u["note"], u["layouts"] = str(res), getattr(res, "note", ""), getattr(res, "layouts", None)
            pack = bool(getattr(res, "items", None))   # (a pack of several: each one and what was not installed; a single upload keeps the answer it always had)
            u["items"], u["failed"] = (res.items, res.failed) if pack else (None, None)
            u["kind"] = getattr(res, "kind", "") if getattr(res, "items", None) else (getattr(res, "kind", "") or u["requested_kind"] or "")   # (a mixed pack: no kind)
        u["state"] = "done"
    except HTTPException as e:
        u["state"], u["error"] = "error", str(e.detail)
    except Exception as e:  # noqa: BLE001 - a bad archive must end as an error state, not a lost thread
        u["state"], u["error"] = "error", f"{type(e).__name__}: {e}"
    finally:
        u["path"].unlink(missing_ok=True)
    metrics.log(0, "import_ok" if u["state"] == "done" else "import_error", name=u["result"] or u["kind"], track=u["kind"])


@router.post("/uploads/{uid}/complete", status_code=202)
def upload_complete(uid: str) -> dict:
    """Unpack in the background (hundreds of MB take longer than a proxy waits); poll GET /uploads/{id}."""
    u = _upload(uid)
    if u["state"] != "uploading" or not u["size"]:
        raise HTTPException(409, "nothing to unpack")
    u["state"] = "extracting"
    threading.Thread(target=_finish, args=(uid,), daemon=True).start()
    return {"state": "extracting"}


class LinkIn(BaseModel):
    kind: Literal["track", "car", "skin"] | None = None
    car: str = Field(default="", max_length=80)
    url: str = Field(min_length=8, max_length=2000)
    pack: bool = False
    source_url: str = ""
    source_official: bool = False


def _fetch_then_finish(uid: str, url: str) -> None:
    u = _uploads[uid]

    def progress(done: int, total: int | None) -> None:
        u["size"], u["total"] = done, total
        _room(0)   # (raises 413 when the plan filled up while this was downloading: the download ends as an error)

    try:
        from app import storage
        left = storage.room()   # a download is cut off at what the plan has left, as well as at the upload cap, and re-checked as it progresses (other uploads may be filling the room meanwhile)
        cap = MAX_UPLOAD if left is None else min(MAX_UPLOAD, left)
        storage.check_room(0)
        download.fetch(download.resolve(url, download.opener()), u["path"], cap, progress)
    except Exception as e:  # noqa: BLE001 - whatever went wrong must reach the panel as text
        u["state"], u["error"] = "error", f"download failed: {e}"
        u["path"].unlink(missing_ok=True)
        metrics.log(0, "import_error", name=u["kind"], track="download")
        return
    u["state"] = "extracting"
    _finish(uid)


@router.post("/uploads/from-link", status_code=202)
def upload_from_link(body: LinkIn) -> dict:
    """The server downloads a MediaFire / Google Drive / Dropbox link itself, then unpacks it (poll GET /uploads/{id})."""
    _need_kind(body.kind)
    if body.car:
        _skin_folder(body.car)
    try:
        download.check_url(body.url)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    _room(0)
    uid = secrets.token_hex(8)
    path = _scratch() / f"upload-{uid}"
    path.write_bytes(b"")
    _uploads[uid] = {"path": path, "kind": body.kind or "", "requested_kind": body.kind, "car": body.car, "pack": body.pack, "source": catalog.check_source(body.source_url, body.source_official), "size": 0, "total": None, "state": "downloading", "result": None, "error": None}
    threading.Thread(target=_fetch_then_finish, args=(uid, body.url), daemon=True).start()
    return {"id": uid}


@router.get("/uploads/{uid}")
def upload_status(uid: str) -> dict:
    u = _upload(uid)
    return {k: u.get(k) for k in ("kind", "requested_kind", "size", "total", "state", "result", "note", "layouts", "items", "failed", "error")}


class InboxIn(BaseModel):
    file: str  # a file name inside the inbox dir
    pack: bool = False
    source_url: str = ""
    source_official: bool = False


def _set_ai(track: str, layout: str, fast: bytes, pit: bytes) -> dict:
    """The two AI lines of a layout that is already installed (its `ai/` was cut off at upload): checked, the pit entry worked out, and both kept for the pace bot, through the same functions as an upload."""
    from app import pitentry
    base = _tracks_dir() / track
    lay = base if layout == "-" else base / layout
    with tempfile.TemporaryDirectory(dir=_scratch()) as tmp:
        top = Path(tmp) / track   # (the functions below take the name of the track from its folder)
        lay2 = top if layout == "-" else top / layout
        (lay2 / "data").mkdir(parents=True)
        (lay2 / "ai").mkdir()
        for name, blob in zip(pitentry.LINES, (fast, pit)):
            (lay2 / "ai" / name).write_bytes(blob)
        rep = pitentry.report(top)
        if rep[0]["ai"] != "ok" or rep[0]["pit_entry"] is None:
            raise HTTPException(400, f"the AI lines are not usable: {rep[0]['ai'] if rep[0]['ai'] != 'ok' else 'no pit entry could be worked out'}")   # (nothing was written: what was kept stays)
        stage = Path(tempfile.mkdtemp(dir=_scratch()))
        try:
            pitentry.stage_lines(top, stage)
            with catalog.mutation_lock:   # (the check and the writes together: an upload replacing the track cannot slip between them)
                if not (lay / "data").is_dir():
                    raise HTTPException(404, "that track/layout is not installed")
                if pitentry.commit_lines(stage, track) != 1 or pitentry.write_all(top) != 1:   # (both swallow their I/O errors: a 200 only when both were kept)
                    raise HTTPException(500, "the AI lines could not be saved")
        finally:
            shutil.rmtree(stage, ignore_errors=True)
    return {"track": track, "layout": layout} | {k: v for k, v in rep[0].items() if k not in ("layout", "models_ini")}   # (models_ini is about an upload's files: not known here)


@router.post("/tracks/{track}/layouts/{layout}/ai", dependencies=[Depends(require("admin"))])
async def upload_track_ai(track: str, layout: str, fast_lane: UploadFile, pit_lane: UploadFile) -> dict:
    """Gives an installed layout its AI lines without uploading the track again (`layout` "-" = the track is one layout). Both files are needed; a bad pair is a 400 and keeps what was there."""
    from app import pitentry
    if pitentry.store_path(track, "" if layout == "-" else layout) is None or pitentry.lines_path(track, "" if layout == "-" else layout) is None:   # (the same rules as where they are kept: «a..b» passes NAME but has no place)
        raise HTTPException(400, "invalid name")
    blobs = [await f.read(pitentry.MAX_BYTES + 1) for f in (fast_lane, pit_lane)]
    if any(len(b) > pitentry.MAX_BYTES for b in blobs):
        raise HTTPException(400, "an AI file is too big")
    return await run_in_threadpool(_set_ai, track, layout, *blobs)


@router.post("/tracks/import", status_code=201)
async def import_track(body: InboxIn) -> dict:
    """Unpack a .zip that was copied to the server's inbox (for archives over the proxy's upload limit)."""
    src = inbox_dir() / _safe(body.file)
    if not src.is_file():
        raise HTTPException(404, f"{body.file!r} is not in the inbox")
    _room(0)   # (the archive is already in the data folder, so it is already counted: it is the installed size that is checked, in _extract)
    return _installed(await run_in_threadpool(_extract, src, _tracks_dir(), body.pack, catalog.check_source(body.source_url, body.source_official)), "track")


@router.post("/tracks", status_code=201)
async def upload_track(file: UploadFile, pack: bool = False, source_url: str = "", source_official: bool = False) -> dict:
    return _installed(await _unzip_upload(file, _tracks_dir(), pack, source_url, source_official), "track")


@router.post("/entry_list")
def entry_list_builder(rows: list[EntryListRow]) -> list[dict]:
    return build_entry_list(rows)


# --- fixed setups (admin only): `FIXED_SETUP=<name>` in an entry makes acServer lock that car to setups/<name>.ini -------------------------------
MAX_SETUP = 256 * 1024
_admin = [Depends(require("admin"))]


def _setup_name(name: str) -> str:
    from app.schemas.servers import _setup_name as check   # one rule for the API, the entry list and the file name
    try:
        return check(name)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


def _wants_setup(session: dict | None, name: str) -> bool:
    session = session or {}
    return name in (session.get("car_setups") or {}).values() or any(e.get("fixed_setup") == name for e in session.get("entries") or [])


def setup_users(name: str) -> list[str]:
    """Where a setup is still chosen: a server's session or entry list, or a saved event. Used to refuse deleting it."""
    from sqlmodel import Session, select

    from app.db import engine
    from app.models import Championship, Event, LeagueMember, Server
    users = []
    with Session(engine) as sess:
        users += [f"league {c.name}" for c in sess.exec(select(Championship)).all() if name in (c.car_setups or {}).values()]
        users += [f"driver {m.name or m.guid} (league {m.championship_id})" for m in sess.exec(select(LeagueMember).where(LeagueMember.fixed_setup == name)).all()]
        users += [f"server {s.name}" for s in sess.exec(select(Server)).all() if _wants_setup(s.session, name) or any(e.get("FIXED_SETUP") == f"{name}.ini" for e in s.entry_list or [])]
        users += [f"event {ev.title}" for ev in sess.exec(select(Event)).all() if _wants_setup(ev.data, name)]
    return users


def _free_sections(text: str) -> str:
    """acServer locks every section a fixed setup has: fuel, tyres, pressures and pit strategy are dropped so the driver keeps them."""
    out, keep = [], True
    for line in text.splitlines(keepends=True):
        t = line.strip()
        if t.startswith("[") and t.endswith("]"):
            n = t[1:-1].strip().upper()
            keep = not (n in ("FUEL", "TYRES") or n.startswith(("PRESSURE_", "PIT")))
        if keep:
            out.append(line)
    return "".join(out)


@router.get("/setups", dependencies=_admin)
def list_setups() -> list[dict]:
    return [{"name": p.stem, "size": p.stat().st_size} for p in sorted(setups_dir().glob("*.ini")) if p.is_file() and not p.is_symlink()]


@router.put("/setups/{name}", status_code=201, dependencies=_admin)
async def put_setup(name: str, request: Request) -> dict:
    """The body is the setup's .ini as it comes out of the game. Replacing one that is in use is fine (the swap is atomic); the next session start reads the new one."""
    name = _setup_name(name)
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_SETUP:
            raise HTTPException(413, f"a setup is a small text file ({MAX_SETUP >> 10} KB at most)")
    raw = bytes(data).removeprefix(b"\xef\xbb\xbf")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(400, "the setup is not a text (UTF-8) file") from None
    if not text.strip() or "\0" in text:
        raise HTTPException(400, "the setup is empty or not a text file")
    raw = _free_sections(text).encode()
    d = setups_dir()
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.chmod(tmp, 0o644)   # mkstemp makes it 0600: the acServer runs as another user on a client host and could not read it (permission denied, no start)
        os.replace(tmp, d / f"{name}.ini")
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return {"name": name, "size": len(raw)}


@router.delete("/setups/{name}", dependencies=_admin)
def delete_setup(name: str) -> dict:
    name = _setup_name(name)
    path = setups_dir() / f"{name}.ini"
    if not path.is_file():
        raise HTTPException(404, f"no setup called {name!r}")
    users = setup_users(name)
    if users:
        raise HTTPException(409, f"{name!r} is still chosen by: {', '.join(users)}")
    path.unlink()
    return {"deleted": name}
