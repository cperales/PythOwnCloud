"""
Creating the storage root as a directory must not add a "." row to the database.
"""

import base64

import pytest
from fastapi.testclient import TestClient

import pythowncloud.db as db
from pythowncloud.config import settings
from pythowncloud.passwords import hash_password
from test_s3_uploads import S3_ACCESS_KEY, S3_SECRET_KEY, _put

API_KEY = "root-row-key"
PASSWORD = "root-row-password"
BASIC = {"Authorization": "Basic " + base64.b64encode(f"admin:{PASSWORD}".encode()).decode()}


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    """TestClient with a real database, so the rows can be inspected."""
    import pythowncloud.main as main
    import pythowncloud.infrastructure.fast_api as fast_api

    async def no_scan(container=None):
        return {}

    path = tmp_path_factory.mktemp("root-row")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "storage_path", str(path))
        mp.setattr(settings, "db_path_dir", str(path))
        mp.setattr(settings, "api_key", API_KEY)
        mp.setattr(settings, "login_password_hash", hash_password(PASSWORD))
        mp.setattr(settings, "s3_access_key", S3_ACCESS_KEY)
        mp.setattr(settings, "s3_secret_key", S3_SECRET_KEY)
        mp.setattr(fast_api, "run_scan", no_scan)
        with TestClient(main.app) as test_client:
            yield test_client


REQUESTS = {
    "s3-directory-marker": lambda c: _put(c, "/storage//", b""),
    "rest-mkdir": lambda c: c.post("/mkdir/", headers={"X-API-Key": API_KEY}),
    "webdav-mkcol": lambda c: c.request("MKCOL", "/dav/", headers=BASIC),
}


@pytest.mark.parametrize("send", REQUESTS.values(), ids=REQUESTS.keys())
def test_root_gets_no_row(client, send):
    resp = send(client)

    assert resp.status_code in (200, 201)
    assert client.portal.call(db.get_file_row, ".") is None
