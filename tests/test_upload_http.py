"""
Uploads over HTTP, now that every protocol goes through UploadService
(issue #36, step 3a). Covers what the shared rules fix:

- PUT under a path where a parent is a file answered 500.
- S3 PUT or multipart completion onto a folder answered 500.
- CompleteMultipartUpload without parts wrote a 0-byte file.
- uploadId went into a file path unchecked.
- REST and WebDAV wrote and hashed uploads on the event loop.
"""

import asyncio
import base64
import hashlib
import json
import re
import threading
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import pythowncloud.db as db
import pythowncloud.thumbnails as thumbnails
from pythowncloud.config import settings
from pythowncloud.domain.repositories import ThumbnailResult
from pythowncloud.passwords import hash_password
from test_s3_uploads import (
    S3_ACCESS_KEY,
    S3_SECRET_KEY,
    _complete_xml,
    _initiate,
    _post,
    _put,
    _sign,
)

API_KEY = "upload-http-key"
PASSWORD = "upload-http-password"
REST = {"X-API-Key": API_KEY}
BASIC = {"Authorization": "Basic " + base64.b64encode(f"admin:{PASSWORD}".encode()).decode()}


@pytest.fixture(scope="module")
def storage(tmp_path_factory):
    return tmp_path_factory.mktemp("upload-http")


@pytest.fixture(scope="module")
def client(storage, tmp_path_factory):
    import pythowncloud.main as main
    import pythowncloud.infrastructure.fast_api as fast_api

    async def no_scan(container=None):
        return {}

    async def fake_thumbnail(source, dest, ext):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"webp")
        return ThumbnailResult.MADE

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "storage_path", str(storage))
        mp.setattr(settings, "db_path_dir", str(tmp_path_factory.mktemp("upload-http-db")))
        mp.setattr(settings, "thumbnails_dir", str(tmp_path_factory.mktemp("upload-http-thumbs")))
        mp.setattr(settings, "api_key", API_KEY)
        mp.setattr(settings, "login_password_hash", hash_password(PASSWORD))
        mp.setattr(settings, "s3_access_key", S3_ACCESS_KEY)
        mp.setattr(settings, "s3_secret_key", S3_SECRET_KEY)
        mp.setattr(settings, "thumb_idle_seconds", 0)
        mp.setattr(thumbnails, "generate_thumbnail", fake_thumbnail)
        mp.setattr(fast_api, "run_scan", no_scan)
        with TestClient(main.app) as test_client:
            yield test_client


def _rest(client, path, body):
    return client.put(f"/files/{path}", content=body, headers=REST)


def _dav(client, path, body):
    return client.put(f"/dav/{path}", content=body, headers=BASIC)


def _s3(client, path, body):
    return _put(client, f"/storage/{path}", body)


def _multipart(client, path, body):
    upload_id = _initiate(client, path)
    etag = _put(client, f"/storage/{path}", body, [("partNumber", "1"), ("uploadId", upload_id)]).headers["ETag"]
    return _post(client, f"/storage/{path}", [("uploadId", upload_id)], _complete_xml({1: etag}))


PROTOCOLS = {"rest": _rest, "webdav": _dav, "s3": _s3, "multipart": _multipart}


def _row(client, path):
    return client.portal.call(db.get_file_row, path)


def _no_temp_files():
    return not list(settings.tus_upload_path.glob("tmp-*"))


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_upload_is_listed_hashed_and_thumbnailed(client, protocol):
    body = f"picture by {protocol}".encode()
    folder = f"all/{protocol}"
    assert client.get(f"/files/", headers=REST).status_code == 200  # fill the listing cache

    assert PROTOCOLS[protocol](client, f"{folder}/p.jpg", body).status_code in (200, 201)

    row = _row(client, f"{folder}/p.jpg")
    assert row["checksum"] == hashlib.sha256(body).hexdigest()
    md5 = hashlib.md5(body).hexdigest()
    assert row["md5"] == (f"{md5}-1" if protocol == "multipart" else md5)
    assert row["size"] == len(body)
    client.portal.call(client.app.state.container.thumbnail_queue.wait_empty)
    assert thumbnails.thumb_path_for(f"{folder}/p.jpg").exists()
    items = client.get(f"/files/{folder}/", headers=REST).json()["items"]
    assert [i["name"] for i in items] == ["p.jpg"]
    assert _no_temp_files()


@pytest.mark.parametrize("protocol, status", [("rest", 409), ("webdav", 409), ("s3", 409), ("multipart", 409)])
def test_upload_under_a_file_is_409(client, storage, protocol, status):
    (storage / "plain").write_bytes(b"a file")

    response = PROTOCOLS[protocol](client, "plain/below.txt", b"x")

    assert response.status_code == status
    assert (storage / "plain").read_bytes() == b"a file"
    assert _no_temp_files()


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_upload_onto_a_folder_is_400(client, storage, protocol):
    (storage / "folder").mkdir(exist_ok=True)
    (storage / "folder" / "kept.txt").write_bytes(b"kept")

    response = PROTOCOLS[protocol](client, "folder", b"x")

    assert response.status_code == 400
    assert (storage / "folder" / "kept.txt").read_bytes() == b"kept"


def test_complete_without_parts_keeps_the_object(client, storage):
    assert _s3(client, "empty/keep.bin", b"important").status_code == 200
    upload_id = _initiate(client, "empty/keep.bin")

    response = _post(client, "/storage/empty/keep.bin", [("uploadId", upload_id)], _complete_xml({}))

    assert response.status_code == 400 and "<Code>MalformedXML</Code>" in response.text
    assert (storage / "empty" / "keep.bin").read_bytes() == b"important"


def test_complete_with_a_part_missing_its_etag_is_refused(client, storage):
    upload_id = _initiate(client, "partial/all.bin")
    etags = {
        n: _put(client, "/storage/partial/all.bin", bytes([n]) * 10,
                [("partNumber", str(n)), ("uploadId", upload_id)]).headers["ETag"]
        for n in (1, 2)
    }
    body = _complete_xml(etags).replace(f"<ETag>{etags[2]}</ETag>".encode(), b"")

    response = _post(client, "/storage/partial/all.bin", [("uploadId", upload_id)], body)

    assert response.status_code == 400 and "<Code>MalformedXML</Code>" in response.text
    assert not (storage / "partial" / "all.bin").exists()
    retried = _post(client, "/storage/partial/all.bin", [("uploadId", upload_id)], _complete_xml(etags))
    assert retried.status_code == 200


@pytest.mark.parametrize("number", ["abc", "0", "-1", "10001"])
def test_bad_part_number_is_invalid_argument(client, number):
    upload_id = _initiate(client, "numbers.bin")

    response = _put(client, "/storage/numbers.bin", b"x", [("partNumber", number), ("uploadId", upload_id)])

    assert response.status_code == 400 and "<Code>InvalidArgument</Code>" in response.text


def _object(client, method, path, extra=None):
    url, headers = _sign(method, f"/storage/{path}")
    return client.request(method, url, headers={**headers, **(extra or {})})


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_download_etag_is_the_md5_of_the_listing(client, protocol):
    """rclone compares the ETag of a download with the MD5 of what arrived."""
    body = f"download me, {protocol}".encode()
    path = f"etag/{protocol}.txt"
    assert PROTOCOLS[protocol](client, path, body).status_code in (200, 201)
    md5 = hashlib.md5(body).hexdigest()
    expected = f'"{md5}-1"' if protocol == "multipart" else f'"{md5}"'

    get, head = _object(client, "GET", path), _object(client, "HEAD", path)

    assert get.content == body
    assert get.headers["ETag"] == head.headers["ETag"] == expected


def test_download_etag_of_a_file_changed_on_disk_is_not_an_md5(client, storage):
    assert _s3(client, "etag/edited.txt", b"before").status_code == 200
    (storage / "etag" / "edited.txt").write_bytes(b"edited outside the app")

    get, head = _object(client, "GET", "etag/edited.txt"), _object(client, "HEAD", "etag/edited.txt")

    assert get.content == b"edited outside the app"
    assert get.headers["ETag"] == head.headers["ETag"]
    assert not re.fullmatch(r'"[0-9a-f]{32}"', get.headers["ETag"])


def test_download_resumes_with_if_range(client):
    assert _s3(client, "etag/resume.bin", b"0123456789").status_code == 200
    etag = _object(client, "GET", "etag/resume.bin").headers["ETag"]

    resumed = _object(client, "GET", "etag/resume.bin", {"Range": "bytes=4-", "If-Range": etag})
    changed = _object(client, "GET", "etag/resume.bin", {"Range": "bytes=4-", "If-Range": '"other"'})

    assert resumed.status_code == 206 and resumed.content == b"456789"
    assert changed.status_code == 200 and changed.content == b"0123456789"


def test_upload_id_cannot_reach_other_files(client, storage):
    """An id is only ever a file name the server made itself."""
    outside = settings.tus_upload_path.parent / "victim.meta"
    outside.write_text(json.dumps({"parts": {}}))
    upload_id = "../victim"

    part = _put(client, "/storage/x.bin", b"x", [("partNumber", "1"), ("uploadId", upload_id)])
    url, headers = _sign("DELETE", "/storage/x.bin", [("uploadId", upload_id)])
    abort = client.delete(url, headers=headers)

    assert part.status_code == 404 and "<Code>NoSuchUpload</Code>" in part.text
    assert abort.status_code == 204
    assert outside.exists()


def test_upload_started_before_the_deploy_completes(client, storage):
    """The .meta and .part files keep their format."""
    upload_id = "s3-" + "0123456789abcdef" * 2
    body = b"part from the old server"
    etag = f'"{hashlib.md5(body).hexdigest()}"'
    uploads_dir = settings.tus_upload_path
    (uploads_dir / f"{upload_id}.part.1").write_bytes(body)
    (uploads_dir / f"{upload_id}.meta").write_text(json.dumps({
        "upload_id": upload_id,
        "bucket": "storage",
        "key": "old/upload.bin",
        "created_at": datetime.now(tz=timezone.utc).isoformat(),
        "parts": {"1": {"size": len(body), "etag": etag}},
    }))

    response = _post(client, "/storage/old/upload.bin", [("uploadId", upload_id)], _complete_xml({1: etag}))

    assert response.status_code == 200
    assert (storage / "old" / "upload.bin").read_bytes() == body
    assert not list(uploads_dir.glob(f"{upload_id}*"))


def test_upload_through_a_symlink_indexes_the_target(client, storage):
    (storage / "links").mkdir()
    (storage / "links" / "real.txt").write_bytes(b"old")
    (storage / "links" / "alias.txt").symlink_to("real.txt")

    assert _rest(client, "links/alias.txt", b"through the link").status_code == 200

    assert (storage / "links" / "real.txt").read_bytes() == b"through the link"
    assert _row(client, "links/real.txt")["size"] == len(b"through the link")
    assert _row(client, "links/alias.txt") is None


def test_upload_through_a_link_out_of_storage_is_403(client, storage, tmp_path):
    (storage / "escape").symlink_to(tmp_path)
    try:
        assert _rest(client, "escape/x.txt", b"x").status_code == 403
        assert _dav(client, "escape/x.txt", b"x").status_code == 403
        assert _s3(client, "escape/x.txt", b"x").status_code == 403
        assert not (tmp_path / "x.txt").exists()
    finally:
        (storage / "escape").unlink()


def test_webdav_has_no_size_limit(client, storage, monkeypatch):
    monkeypatch.setattr(settings, "max_upload_bytes", 4)

    assert _dav(client, "big/dav.bin", b"more than four").status_code == 201
    assert _rest(client, "big/rest.bin", b"more than four").status_code == 413
    assert _s3(client, "big/s3.bin", b"more than four").status_code == 400


@pytest.mark.parametrize("protocol", ["rest", "webdav"])
def test_writing_an_upload_does_not_block_the_loop(client, monkeypatch, protocol):
    """The write is held open until /health has answered on the same loop."""
    import httpx

    import pythowncloud.infrastructure.repositories.local_staging as staging
    import pythowncloud.main as main

    started, release = threading.Event(), threading.Event()
    finished_waiting = []
    real = staging.LocalStagedFile.write_sync

    def slow_write(self, chunk):
        started.set()
        finished_waiting.append(release.wait(timeout=5))
        real(self, chunk)

    monkeypatch.setattr(staging.LocalStagedFile, "write_sync", slow_write)
    url, headers = {"rest": ("/files/slow.bin", REST), "webdav": ("/dav/slow.bin", BASIC)}[protocol]

    async def scenario():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
            upload = asyncio.create_task(http.put(url, content=b"x" * 64, headers=headers))
            await asyncio.to_thread(started.wait, 5)
            health = await asyncio.wait_for(http.get("/health"), timeout=10)
            release.set()
            return health, await upload

    health, upload = asyncio.run(scenario())

    assert health.status_code == 200 and upload.status_code in (200, 201)
    assert finished_waiting and all(finished_waiting), "/health only answered after the write gave up waiting"
