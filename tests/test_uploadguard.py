import io
import zipfile

import pytest
from conftest import ADMIN
from fastapi.testclient import TestClient

from app import content, uploadguard
from app.main import app

client = TestClient(app, headers=ADMIN)


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for n, b in files.items():
            zf.writestr(n, b)
    return buf.getvalue()


def test_member_names_are_checked_whatever_the_separator():
    assert uploadguard.safe_member("car/./data.acd") == "car/data.acd"
    for bad in ("../x", "a/../../x", "/etc/passwd", "a\\..\\x", "C:\\x", "C:/x", "a\0b", ""):
        with pytest.raises(uploadguard.Rejected):
            uploadguard.safe_member(bad)


def test_zip_limits_count_total_and_single_file():
    z = zipfile.ZipFile(io.BytesIO(_zip({"c/a": b"x" * 100, "c/b": b"y" * 100})))
    uploadguard.check_zip(z)
    with pytest.raises(uploadguard.Rejected, match="too many"):
        uploadguard.check_zip(z, max_files=1)
    with pytest.raises(uploadguard.Rejected, match="limit"):
        uploadguard.check_zip(z, max_total=150)
    with pytest.raises(uploadguard.Rejected, match="too big"):
        uploadguard.check_zip(z, max_file=50)


def test_pack_keeps_what_acserver_reads_for_cars_and_tracks():
    keep = uploadguard.keep_in_pack
    assert keep("car", "data.acd") and keep("car", "data/engine.ini") and keep("car", "ui/ui_car.json") and keep("car", "skins/red/ui_skin.json")
    assert not keep("car", "car.kn5") and not keep("car", "skins/red/body.dds") and not keep("car", "sfx/car.bank") and not keep("car", "ui/badge.png")
    assert keep("track", "data/surfaces.ini") and keep("track", "gp/data/surfaces.ini") and keep("track", "models.ini") and keep("track", "models_gp.ini")
    assert keep("track", "ui/gp/ui_track.json") and keep("track", "map.png")
    assert keep("track", "imola.kn5") and keep("track", "IMOLA.KN5") and not keep("track", "gp/imola.kn5") and not keep("track", "texture/asphalt.dds") and not keep("track", "ai/fast_lane.ai")


def test_pack_upload_drops_models_and_textures_but_keeps_skin_names():
    files = {"pk_car/data.acd": b"d", "pk_car/ui/ui_car.json": b'{"name": "pk"}', "pk_car/pk_car.kn5": b"K" * 5000,
             "pk_car/skins/red/body.dds": b"T" * 3000, "pk_car/sfx/a.bank": b"S"}
    r = client.post("/api/v1/content/cars?pack=true", files={"file": ("pk.zip", _zip(files), "application/zip")})
    assert r.status_code == 201, r.text
    d = content._cars_dir() / "pk_car"
    assert (d / "data.acd").is_file() and (d / "ui" / "ui_car.json").is_file()
    assert not (d / "pk_car.kn5").exists() and not (d / "sfx").exists() and not any(d.rglob("*.dds"))
    assert (d / "skins" / "red").is_dir()                                                   # the skin name survives (the entry list needs it)
    full = client.post("/api/v1/content/cars", files={"file": ("pk2.zip", _zip({k.replace("pk_car", "pk_full"): v for k, v in files.items()}), "application/zip")})
    assert full.status_code == 201 and not (content._cars_dir() / "pk_full" / "pk_full.kn5").exists()   # without ?pack it is cut down all the same


def test_unsafe_or_bomb_archives_are_refused_with_a_sentence():
    r = client.post("/api/v1/content/cars", files={"file": ("bad.zip", _zip({"x/../../evil": b"1"}), "application/zip")})
    assert r.status_code == 400 and "unsafe" in r.text


def _track_zip(name: str) -> bytes:
    return _zip({f"{name}/models.ini": b"[MODEL_0]", f"{name}/data/surfaces.ini": b"[SURFACE_0]", f"{name}/{name}.kn5": b"K" * 500})


def test_a_car_sent_as_a_track_and_a_track_sent_as_a_car_are_installed_where_they_belong():
    car = _zip({"mix_car/data.acd": b"d", "mix_car/ui/ui_car.json": b'{"name": "mix"}', "mix_car/mix_car.kn5": b"K" * 500})
    r = client.post("/api/v1/content/tracks", files={"file": ("c.zip", car, "application/zip")})        # a car, uploaded as a track
    assert r.status_code == 201 and r.json()["car"] == "mix_car" and "installed as a car" in r.json()["note"], r.text
    assert (content._cars_dir() / "mix_car" / "data.acd").is_file() and not (content._tracks_dir() / "mix_car").exists()
    r = client.post("/api/v1/content/cars", files={"file": ("t.zip", _track_zip("mix_track"), "application/zip")})   # a track, uploaded as a car
    assert r.status_code == 201 and r.json()["track"] == "mix_track" and "installed as a track" in r.json()["note"], r.text
    assert (content._tracks_dir() / "mix_track" / "models.ini").is_file() and not (content._cars_dir() / "mix_track").exists()
    ok = client.post("/api/v1/content/tracks", files={"file": ("ok.zip", _track_zip("right_track"), "application/zip")})
    assert ok.json()["track"] == "right_track" and "note" not in ok.json()                              # correct uploads answer as before (plus the per-layout report)


def test_an_uploaded_track_keeps_its_pit_entry_though_its_ai_folder_is_cut(tmp_path):
    from test_pitentry import _track
    from app import pitentry
    lay = _track(tmp_path / "src")   # (a layout "gp" with its two AI lines)
    files = {"pe_track/models_gp.ini": b"[MODEL_0]", "pe_track/gp/data/surfaces.ini": b"[SURFACE_0]", "pe_track/pe_track.kn5": b"K" * 500,
             "pe_track/gp/ai/fast_lane.ai": (lay / "ai" / "fast_lane.ai").read_bytes(), "pe_track/gp/ai/pit_lane.ai": (lay / "ai" / "pit_lane.ai").read_bytes()}
    r = client.post("/api/v1/content/tracks", files={"file": ("pe.zip", _zip(files), "application/zip")})
    assert r.status_code == 201, r.text
    installed = content._tracks_dir() / "pe_track"
    assert not (installed / "gp" / "ai").exists(), "the AI lines are not part of the server pack"
    assert 0.60 <= pitentry.read("pe_track", "gp") <= 0.64, "but the pit entry worked out from them stays, for the hub's warning before the pit lane"
    assert list(installed.rglob("pit_entry*")) == [], "kept in the manager's data folder, not in the track (its folders are hashed and offered to the drivers)"


def test_detect_kind_says_nothing_when_it_is_not_clear(tmp_path):
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "readme.txt").write_text("?")
    assert uploadguard.detect_kind(tmp_path / "x") is None
    both = tmp_path / "both"
    (both / "ui").mkdir(parents=True)
    (both / "ui" / "ui_car.json").write_text("{}")
    (both / "models.ini").write_text("[M]")
    assert uploadguard.detect_kind(both) is None                                                           # car and track markers: the uploader's choice stands


@pytest.mark.parametrize("marker", ["data.acd", "MODELS.ini", "data/surfaces.ini", "ui/gp/ui_track.json"])
def test_directories_are_not_kind_markers(tmp_path, marker):
    (tmp_path / marker).mkdir(parents=True)
    assert uploadguard.detect_kind(tmp_path) is None


@pytest.mark.parametrize("marker,kind", [("DATA.ACD", "car"), ("MODELS_gp.INI", "track")])
def test_top_level_file_markers_ignore_case(tmp_path, marker, kind):
    (tmp_path / marker).write_bytes(b"x")
    assert uploadguard.detect_kind(tmp_path) == kind


@pytest.fixture
def isolated_uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(content.settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(content, "_uploads", {})
    # Execute workers synchronously so assertions observe completion without polling races.
    monkeypatch.setattr(content.threading, "Thread", lambda target, args, daemon: type(
        "Worker", (), {"start": lambda self: target(*args)})())
    logs = []
    monkeypatch.setattr(content.metrics, "log", lambda *args, **kwargs: logs.append((args, kwargs)))
    return logs


@pytest.mark.parametrize("via", ["chunks", "link"])
@pytest.mark.parametrize("effective", ["car", "track"])
@pytest.mark.parametrize("pack", [False, True])
def test_background_upload_reports_effective_kind_and_prunes_correctly(isolated_uploads, monkeypatch, via, effective, pack):
    asked = "track" if effective == "car" else "car"
    name = "redirected"
    files = {f"{name}/data/physics.ini": b"physics", f"{name}/model.kn5": b"model"}
    if effective == "car":
        files.update({f"{name}/data.acd": b"car", f"{name}/ui/ui_car.json": b"{}", f"{name}/skins/red/body.dds": b"texture"})
        marker = "data.acd"
    else:
        files.update({f"{name}/models_gp.ini": b"models", f"{name}/gp/data/surfaces.ini": b"surfaces", f"{name}/ui/gp/ui_track.json": b"{}"})
        marker = "models_gp.ini"
    archive = _zip(files)
    body = {"kind": asked, "pack": pack}
    if via == "chunks":
        r = client.post("/api/v1/content/uploads", json=body)
        assert r.status_code == 201, r.text
        uid = r.json()["id"]
        split = len(archive) // 2
        for offset, part in [(0, archive[:split]), (split, archive[split:])]:
            assert client.put(f"/api/v1/content/uploads/{uid}?offset={offset}", content=part).status_code == 200
        assert client.post(f"/api/v1/content/uploads/{uid}/complete").status_code == 202
    else:
        monkeypatch.setattr(content.download, "check_url", lambda url: None)
        monkeypatch.setattr(content.download, "opener", lambda: None)
        monkeypatch.setattr(content.download, "resolve", lambda url, opener: url)
        def fetch(url, path, limit, progress):
            path.write_bytes(archive)
            progress(len(archive), len(archive))
        monkeypatch.setattr(content.download, "fetch", fetch)
        r = client.post("/api/v1/content/uploads/from-link", json=body | {"url": "https://example.test/mod.zip"})
        assert r.status_code == 202, r.text
        uid = r.json()["id"]
    status = client.get(f"/api/v1/content/uploads/{uid}").json()
    assert status["state"] == "done", status
    assert status["kind"] == effective and status["requested_kind"] == asked
    assert status["result"] == name and f"installed as a {effective}" in status["note"]
    dest = content._content_dir() / f"{effective}s" / name
    assert (dest / marker).is_file()
    assert not (content._content_dir() / f"{asked}s" / name).exists()
    assert (dest / "model.kn5").exists() == (effective == "track")
    if effective == "car":
        assert (dest / "data.acd").is_file() and not (dest / "data").exists()   # loose data/ is packed
        assert (dest / "ui/ui_car.json").is_file()
        assert (dest / "skins/red").is_dir()
        assert not (dest / "skins/red/body.dds").exists()
    else:
        assert (dest / "data/physics.ini").is_file()
        assert (dest / "gp/data/surfaces.ini").is_file()
        assert (dest / "ui/gp/ui_track.json").is_file()
    assert isolated_uploads[-1] == ((0, "import_ok"), {"name": name, "track": effective})


@pytest.mark.parametrize("asked", ["car", "track"])
def test_ambiguous_upload_respects_requested_destination(isolated_uploads, asked):
    archive = _zip({"both/data.acd": b"car", "both/models.ini": b"track"})
    r = client.post(f"/api/v1/content/{asked}s", files={"file": ("both.zip", archive, "application/zip")})
    assert r.status_code == 201, r.text
    assert r.json() == {asked: "both"}
    folder = content._content_dir() / f"{asked}s/both"
    assert (folder / "data.acd").is_file() is (asked == "car")   # a track pack keeps data/ and models*.ini, not a loose data.acd
    assert (folder / "models.ini").is_file() is (asked == "track")   # and a car pack keeps data.acd, not a loose models.ini


def test_inbox_reports_redirected_destination(isolated_uploads):
    (content.inbox_dir() / "car.zip").write_bytes(_zip({"inbox_car/data.acd": b"car"}))
    r = client.post("/api/v1/content/tracks/import", json={"file": "car.zip"})
    assert r.status_code == 201, r.text
    assert r.json()["car"] == "inbox_car" and "installed as a car" in r.json()["note"]
    assert (content._cars_dir() / "inbox_car/data.acd").is_file()
    assert not (content._tracks_dir() / "inbox_car").exists()


def test_track_upload_without_pack_keeps_only_server_files_and_the_live_map(isolated_uploads):
    files = {"live_t/models.ini": b"[MODEL_0]", "live_t/data/surfaces.ini": b"[S]", "live_t/data/map.ini": b"[PARAMETERS]",
             "live_t/map.png": b"P", "live_t/ui/ui_track.json": b'{"name": "t"}', "live_t/live_t.kn5": b"K" * 5000,
             "live_t/texture/asphalt.dds": b"T" * 3000, "live_t/ai/fast_lane.ai": b"A" * 100}
    r = client.post("/api/v1/content/tracks", files={"file": ("t.zip", _zip(files), "application/zip")})   # no ?pack
    assert r.status_code == 201, r.text
    d = content._tracks_dir() / "live_t"
    assert sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file()) == [
        "data/map.ini", "data/surfaces.ini", "live_t.kn5", "map.png", "models.ini", "ui/ui_track.json"]


def test_a_blocked_full_track_is_refused_even_though_it_is_cut_down_before_install(tmp_path):
    from sqlmodel import Session

    from app import catalog
    from app.models import BlockedHash
    files = {"bl_t/models.ini": b"[MODEL_0]", "bl_t/data/surfaces.ini": b"[S]", "bl_t/bl_t.kn5": b"K" * 500}
    for name, data in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(data)
    full = catalog.digest_dir(tmp_path / "bl_t")[0]
    with Session(catalog.engine) as sess:   # a rights claim blocked the hash of the FULL track
        sess.add(BlockedHash(hash=full, reason="claim"))
        sess.commit()
    r = client.post("/api/v1/content/tracks", files={"file": ("bl.zip", _zip(files), "application/zip")})
    assert r.status_code == 403 and "rights claim" in r.text
    assert not (content._tracks_dir() / "bl_t").exists()


def test_a_claim_that_lands_while_the_track_is_being_cut_down_still_stops_the_install(monkeypatch):
    from sqlmodel import Session

    from app import catalog
    from app.models import BlockedHash
    files = {"race_t/models.ini": b"[MODEL_0]", "race_t/data/surfaces.ini": b"[S]", "race_t/race_t.kn5": b"K" * 500}
    real_prune = uploadguard.prune
    def prune_then_claim(root, kind):
        full = catalog.digest_dir(root)[0]   # what the upload hashed before the cut
        out = real_prune(root, kind)
        with Session(catalog.engine) as sess:
            sess.add(BlockedHash(hash=full, reason="late claim"))
            sess.commit()
        return out
    monkeypatch.setattr(uploadguard, "prune", prune_then_claim)
    r = client.post("/api/v1/content/tracks", files={"file": ("rt.zip", _zip(files), "application/zip")})
    assert r.status_code == 403 and "rights claim" in r.text
    assert not (content._tracks_dir() / "race_t").exists()


def test_an_uploaded_track_keeps_its_lines_for_the_pace_bot_only_when_it_is_installed(tmp_path, monkeypatch):
    from test_pitentry import _track
    from app import pitentry, storage
    from fastapi import HTTPException
    lay = _track(tmp_path / "src")
    files = {"pl_track/models_gp.ini": b"[MODEL_0]", "pl_track/gp/data/surfaces.ini": b"[SURFACE_0]", "pl_track/pl_track.kn5": b"K" * 500,
             "pl_track/gp/ai/fast_lane.ai": (lay / "ai" / "fast_lane.ai").read_bytes(), "pl_track/gp/ai/pit_lane.ai": (lay / "ai" / "pit_lane.ai").read_bytes()}
    r = client.post("/api/v1/content/tracks", files={"file": ("pl.zip", _zip(files), "application/zip")})
    assert r.status_code == 201, r.text
    kept = pitentry.lines_path("pl_track", "gp")
    first = (kept / "fast_lane.ai").read_bytes()
    assert first == (lay / "ai" / "fast_lane.ai").read_bytes() and (kept / "pit_lane.ai").is_file()
    assert not list((content._tracks_dir() / "pl_track").rglob("fast_lane.ai")), "not inside the track (hashed, sealed, offered to the drivers)"
    # a refused upload (over the quota) must not replace the lines of the track that is installed
    other = dict(files, **{"pl_track/gp/ai/fast_lane.ai": _track(tmp_path / "src2", "gp").joinpath("ai", "fast_lane.ai").read_bytes() + b""})
    import struct
    other["pl_track/gp/ai/fast_lane.ai"] = struct.pack("<4i", 7, 2, 0, 0) + struct.pack("<4fi", 0.0, 0.0, 0.0, 0.0, 0) + struct.pack("<4fi", 5.0, 0.0, 5.0, 7.0, 1)
    monkeypatch.setattr(storage, "check_install", lambda *a, **k: (_ for _ in ()).throw(HTTPException(413, "no room")))
    refused = client.post("/api/v1/content/tracks", files={"file": ("pl2.zip", _zip(other), "application/zip")})
    assert refused.status_code == 413, refused.text
    assert (kept / "fast_lane.ai").read_bytes() == first, "the refused upload did not touch the kept lines"


def test_markers_ignore_the_case_of_names(tmp_path):
    """Mods made on Windows ship «UI/ui_car.json» or «Data/Surfaces.ini»: they must still be recognised on Linux."""
    car = tmp_path / "car" / "audi" / "UI"
    car.mkdir(parents=True)
    (car / "UI_Car.json").write_text("{}")
    trk = tmp_path / "trk" / "monza" / "Data"
    trk.mkdir(parents=True)
    (trk / "Surfaces.ini").write_text("s")
    uitrk = tmp_path / "trk2" / "oval" / "UI" / "Oval"
    uitrk.mkdir(parents=True)
    (uitrk / "UI_Track.json").write_text("{}")
    assert uploadguard.find_content_root(tmp_path / "car") == (tmp_path / "car" / "audi", "car")
    assert uploadguard.find_content_root(tmp_path / "trk")[1] == "track"
    assert uploadguard.find_content_root(tmp_path / "trk2")[1] == "track"


def test_a_new_version_of_a_track_takes_the_old_models_with_it_and_an_old_block_still_holds(tmp_path):
    from sqlmodel import Session

    from app import catalog
    from app.models import BlockedHash
    base = {"ver_t/models.ini": b"[MODEL_0]", "ver_t/data/surfaces.ini": b"[S]"}
    for model in ("old.kn5", "new.kn5"):
        r = client.post("/api/v1/content/tracks", files={"file": ("v.zip", _zip({**base, f"ver_t/{model}": model.encode()}), "application/zip")})
        assert r.status_code == 201, r.text
    assert [p.name for p in (content._tracks_dir() / "ver_t").glob("*.kn5")] == ["new.kn5"]
    old_pack = {"models.ini": b"[MODEL_9]", "data/surfaces.ini": b"[S]"}   # what a claim recorded before: the pack without models
    for name, data in old_pack.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(data)
    with Session(catalog.engine) as sess:
        sess.add(BlockedHash(hash=catalog.digest_dir(tmp_path)[0], reason="claim"))
        sess.commit()
    files = {**{f"old_b/{k}": v for k, v in old_pack.items()}, "old_b/m.kn5": b"M"}
    r = client.post("/api/v1/content/tracks", files={"file": ("b.zip", _zip(files), "application/zip")})
    assert r.status_code == 403, r.text
