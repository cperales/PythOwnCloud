"""
Moving a folder must move the index rows of everything inside it (issue #37).

REST POST /files/move and WebDAV MOVE checked source.is_dir() after
shutil.move, when the source path no longer existed, so a folder took the
single-file branch: only its own row moved, and its files stayed indexed under
the old path. Listings then showed the old folder and not the new one.
"""

import base64

import pytest
from fastapi.testclient import TestClient

import pythowncloud.db as db
from pythowncloud.config import settings
from pythowncloud.passwords import hash_password

API_KEY = "move-folder-key"
PASSWORD = "move-folder-password"
REST = {"X-API-Key": API_KEY}
BASIC = {"Authorization": "Basic " + base64.b64encode(f"admin:{PASSWORD}".encode()).decode()}


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    """TestClient with a real database, so the rows can be inspected."""
    import pythowncloud.main as main
    import pythowncloud.infrastructure.fast_api as fast_api

    async def no_scan(container=None):
        return {}

    path = tmp_path_factory.mktemp("move-folder")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "storage_path", str(path))
        mp.setattr(settings, "db_path_dir", str(path))
        mp.setattr(settings, "api_key", API_KEY)
        mp.setattr(settings, "login_password_hash", hash_password(PASSWORD))
        mp.setattr(fast_api, "run_scan", no_scan)
        with TestClient(main.app) as test_client:
            yield test_client


def _rows(client, prefix):
    return sorted(r["path"] for r in client.portal.call(db.list_all_under, prefix))


def _root_dirs(client):
    resp = client.get("/files/", headers=REST)
    assert resp.status_code == 200
    return {i["name"] for i in resp.json()["items"] if i["is_dir"]}


def _rest_move(client, source, dest):
    return client.post("/files/move", json={"source": source, "destination": dest}, headers=REST)


def _dav_move(client, source, dest):
    return client.request(
        "MOVE", f"/dav/{source}", headers={**BASIC, "Destination": f"http://testserver/dav/{dest}"}
    )


@pytest.mark.parametrize(
    "move, status", [(_rest_move, 200), (_dav_move, 201)], ids=["rest", "webdav"]
)
def test_folder_contents_move_in_the_index(client, move, status):
    name = move.__name__.strip("_")
    src, dst = f"{name}-src", f"{name}-dst"
    for key in ("a.txt", "sub/b.txt"):
        assert client.put(f"/files/{src}/{key}", content=b"x", headers=REST).status_code == 200

    assert move(client, src, dst).status_code == status

    assert _rows(client, src) == []
    assert _rows(client, dst) == [f"{dst}/a.txt", f"{dst}/sub/b.txt"]
    assert dst in _root_dirs(client) and src not in _root_dirs(client)


def test_underscore_folder_does_not_move_its_lookalike(client):
    for key in ("a_b/one.txt", "axb/two.txt"):
        assert client.put(f"/files/{key}", content=b"x", headers=REST).status_code == 200

    assert _rest_move(client, "a_b", "moved").status_code == 200

    assert _rows(client, "moved") == ["moved/one.txt"]
    assert _rows(client, "axb") == ["axb/two.txt"]
