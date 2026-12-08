"""app/appnotice.py: who is told about a new HLH Banners, and what the chat says."""

from app import appnotice


def test_only_an_older_version_is_told_once(monkeypatch):
    monkeypatch.setattr(appnotice, "refresh", lambda: None)
    monkeypatch.setattr(appnotice, "_told", {})
    monkeypatch.setattr(appnotice, "_latest", None)
    assert appnotice.notice("a", "1.8") == []   # (nothing read yet)
    monkeypatch.setattr(appnotice, "_latest", "v1.10")
    es, en = appnotice.notice("a", "1.9")   # (1.10 is newer than 1.9: numbers, not text)
    link = "https://github.com/reiL-0/HLH-Banners/releases/tag/v1.10"
    assert es.endswith(link) and "disponible" in es and en.endswith(link) and "is out" in en
    assert max(len(es), len(en)) < 256
    assert appnotice.notice("a", "1.9") == []   # (not again so soon)
    for current in ("1.10", "2.0", "", "x", "1.9; rm"):
        assert appnotice.notice("b" + current, current) == []


def test_a_strange_tag_is_ignored():
    assert appnotice._version("v1.8/../evil") is None and appnotice._version("v1.7.1") == (1, 7, 1)
