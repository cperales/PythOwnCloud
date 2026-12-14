"""create_app() with in-memory adapters: no database, no disk, state per app."""

import asyncio
import base64
import logging

import pytest
from fastapi.testclient import TestClient

import pythowncloud.infrastructure.fast_api as fast_api
from pythowncloud.config import settings
from pythowncloud.infrastructure.container import build_memory_container
from pythowncloud.passwords import hash_password

API_KEY = "app-factory-key"
AUTH = {"X-API-Key": API_KEY}
PASSWORD = "app-factory-password"
BASIC = {"Authorization": "Basic " + base64.b64encode(f"admin:{PASSWORD}".encode()).decode()}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "storage_path", str(tmp_path / "data"))
    monkeypatch.setattr(settings, "db_path_dir", str(tmp_path / "db"))
    monkeypatch.setattr(settings, "thumbnails_dir", str(tmp_path / "thumbs"))
    monkeypatch.setattr(settings, "tus_upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(settings, "api_key", API_KEY)
    monkeypatch.setattr(settings, "login_password_hash", hash_password(PASSWORD))

    async def no_startup_scan(container=None):
        return {}

    monkeypatch.setattr(fast_api, "run_scan", no_startup_scan)
    return tmp_path


def test_in_memory_app_over_http_creates_no_database(env):
    app = fast_api.create_app(build_memory_container())

    with TestClient(app) as client:
        # login with the memory session store
        r = client.post("/login", data={"password": PASSWORD}, follow_redirects=False)
        assert r.status_code == 303
        assert client.get("/browse/").status_code == 200

        assert client.get("/files/", headers=AUTH).json()["items"] == []

        r = client.put("/files/docs/note.txt", headers=AUTH, content=b"hello memory")
        assert r.status_code == 200
        listed = client.get("/files/docs/", headers=AUTH).json()
        assert [item["name"] for item in listed["items"]] == ["note.txt"]

        found = client.get("/api/search", params={"q": "note"}, headers=AUTH).json()
        assert [row["path"] for row in found["results"]] == ["docs/note.txt"]

        assert client.post("/api/scan", headers=AUTH).status_code == 200
        result = client.get("/api/scan", headers=AUTH).json()["last_scan"]["result"]
        assert "error" not in result and result["scanned"] >= 1

        r = client.request(
            "COPY", "/dav/docs/note.txt",
            headers={**BASIC, "Destination": "http://testserver/dav/copy/note.txt"},
        )
        assert r.status_code == 201
        copied = client.get("/files/copy/", headers=AUTH).json()
        assert [item["name"] for item in copied["items"]] == ["note.txt"]

        r = client.post(
            "/files/move", headers=AUTH,
            json={"source": "docs/note.txt", "destination": "archive/note.txt"},
        )
        assert r.status_code == 200
        docs = client.get("/files/docs/", headers=AUTH)
        assert docs.status_code == 404 or docs.json()["items"] == []
        archived = client.get("/files/archive/", headers=AUTH).json()
        assert [item["name"] for item in archived["items"]] == ["note.txt"]

        assert client.delete("/files/archive/note.txt", headers=AUTH).status_code == 200
        remaining = client.get("/api/search", params={"q": "note"}, headers=AUTH).json()
        assert [row["path"] for row in remaining["results"]] == ["copy/note.txt"]

    assert not (env / "db" / ".pythowncloud.db").exists()
    assert not (env / "db").exists()


def test_two_apps_do_not_share_files_or_sessions(env):
    app_a = fast_api.create_app(build_memory_container())
    app_b = fast_api.create_app(build_memory_container())

    with TestClient(app_a) as a, TestClient(app_b) as b:
        r = a.post("/login", data={"password": PASSWORD}, follow_redirects=False)
        assert r.status_code == 303
        session = r.cookies["session"]
        assert a.get("/browse/").status_code == 200
        unshared = b.get(
            "/browse/", headers={"Cookie": f"session={session}"}, follow_redirects=False
        )
        assert unshared.status_code == 307

        assert a.put("/files/only-a.txt", headers=AUTH, content=b"a").status_code == 200
        assert b.get("/files/", headers=AUTH).json()["items"] == []
        assert b.put("/files/only-b.txt", headers=AUTH, content=b"b").status_code == 200
        a_names = [i["name"] for i in a.get("/files/", headers=AUTH).json()["items"]]
        b_names = [i["name"] for i in b.get("/files/", headers=AUTH).json()["items"]]
        assert a_names == ["only-a.txt"]
        assert b_names == ["only-b.txt"]

        assert a.post("/api/scan", headers=AUTH).status_code == 200
        assert a.get("/api/scan", headers=AUTH).json()["last_scan"]["result"]["scanned"] == 1
        assert b.get("/api/scan", headers=AUTH).json()["last_scan"]["result"] == {}


class UnavailableSessionStore:
    available = False

    async def create(self, token, expires_at):
        pass

    async def valid(self, token):
        return False

    async def delete(self, token):
        pass

    async def purge_expired(self):
        return 0


def test_unavailable_sessions_keep_the_same_responses(env):
    container = build_memory_container()
    container.sessions = UnavailableSessionStore()
    app = fast_api.create_app(container)

    with TestClient(app) as client:
        r = client.post("/login", data={"password": PASSWORD}, follow_redirects=False)
        assert r.status_code == 503

        r = client.get(
            "/browse/", headers={"Cookie": "session=anything"}, follow_redirects=False
        )
        assert r.status_code == 503

        r = client.get("/files/", headers={"Cookie": "session=anything"})
        assert r.status_code == 401


def test_failed_startup_scan_is_logged_and_reported(env, monkeypatch, caplog):
    async def unreadable(container=None):
        raise OSError("drive gone")

    monkeypatch.setattr(fast_api, "run_scan", unreadable)
    # configure_logging(), run by an earlier test, may have cut caplog off
    monkeypatch.setattr(logging.getLogger("pythowncloud"), "propagate", True)

    with TestClient(fast_api.create_app(build_memory_container())) as client:
        status = client.get("/api/scan", headers=AUTH).json()

    assert status["status"] == "idle"
    assert status["last_scan"]["result"] == {"error": "OSError: drive gone"}
    assert "Scan failed" in caplog.text and "drive gone" in caplog.text


def test_no_second_scan_while_the_startup_scan_runs(env, monkeypatch):
    async def endless(container=None):
        await asyncio.Event().wait()

    monkeypatch.setattr(fast_api, "run_scan", endless)

    with TestClient(fast_api.create_app(build_memory_container())) as client:
        assert client.get("/api/scan", headers=AUTH).json()["status"] == "running"
        assert client.post("/api/scan", headers=AUTH).status_code == 409
    # leaving the block cancels the scan: shutdown must not hang
