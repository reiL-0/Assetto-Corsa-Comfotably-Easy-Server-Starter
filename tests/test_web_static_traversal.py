"""The SPA fallback serves only files under app/static: `..%2f` must not reach the sources, the database or the secrets."""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import web


def test_dot_dot_does_not_leave_the_static_folder(tmp_path, monkeypatch):
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<html>spa</html>")
    (static / "ok.js").write_text("ok")
    (tmp_path / "secret.txt").write_text("SECRET")
    monkeypatch.setattr(web, "STATIC", static)
    monkeypatch.setattr(web, "INDEX", static / "index.html")
    app = FastAPI()
    web.mount_spa(app)
    c = TestClient(app)
    assert c.get("/ok.js").text == "ok"
    for url in ("/..%2fsecret.txt", "/%2e%2e/secret.txt", "/..%2f..%2fsecret.txt"):
        assert "SECRET" not in c.get(url).text, url
