"""
Tests for S3 DeleteBucket (DELETE /storage, always refused) and DeleteObjects
(POST /storage?delete), plus S3 XML for 405 responses (issue #14).
"""

import base64
import hashlib
import re

import pytest
from fastapi.testclient import TestClient

from pythowncloud.config import settings
from test_s3_uploads import S3_ACCESS_KEY, S3_SECRET_KEY, _put, _sign

NS = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'


@pytest.fixture(scope="module")
def storage(tmp_path_factory):
    """Point the app and its database at a temp directory; restore afterwards."""
    path = tmp_path_factory.mktemp("s3-bulk-delete")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "storage_path", str(path))
        mp.setattr(settings, "db_path_dir", str(path))
        mp.setattr(settings, "s3_access_key", S3_ACCESS_KEY)
        mp.setattr(settings, "s3_secret_key", S3_SECRET_KEY)
        yield path


@pytest.fixture(scope="module")
def client(storage):
    """TestClient as a context manager, so lifespan opens the database."""
    import pythowncloud.main as main
    import pythowncloud.infrastructure.fast_api as fast_api

    async def no_scan(container=None):
        return {}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(fast_api, "run_scan", no_scan)
        with TestClient(main.app) as test_client:
            yield test_client


def _upload(client, *keys):
    for key in keys:
        assert _put(client, f"/storage/{key}", b"data").status_code == 200


def _delete_body(*keys, quiet=False, namespaced=True):
    objects = "".join(f"<Object><Key>{key}</Key></Object>" for key in keys)
    quiet_xml = "<Quiet>true</Quiet>" if quiet else ""
    ns = f" {NS}" if namespaced else ""
    return f'<?xml version="1.0" encoding="UTF-8"?><Delete{ns}>{quiet_xml}{objects}</Delete>'.encode()


def _delete_objects(client, body, path="/storage", extra_headers=None):
    url, headers = _sign("POST", path, [("delete", "")])
    headers["Content-MD5"] = base64.b64encode(hashlib.md5(body).digest()).decode()
    headers.update(extra_headers or {})
    return client.post(url, content=body, headers=headers)


def _list_keys(client, prefix=""):
    url, headers = _sign("GET", "/storage", [("list-type", "2"), ("prefix", prefix)])
    resp = client.get(url, headers=headers)
    assert resp.status_code == 200
    return re.findall(r"<Key>([^<]+)</Key>", resp.text)


def _deleted(xml):
    return re.findall(r"<Deleted><Key>([^<]+)</Key></Deleted>", xml)


def _errors(xml):
    return re.findall(r"<Error><Key>([^<]*)</Key><Code>([^<]+)</Code>", xml)


class TestDeleteObjects:
    def test_deletes_keys_and_reports_missing_as_deleted(self, client, storage):
        _upload(client, "batch/a.txt", "batch/b.txt", "batch/keep.txt")

        resp = _delete_objects(client, _delete_body("batch/a.txt", "batch/b.txt", "batch/never.txt"))

        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("application/xml")
        assert "<DeleteResult" in resp.text
        assert _deleted(resp.text) == ["batch/a.txt", "batch/b.txt", "batch/never.txt"]
        assert _errors(resp.text) == []
        assert not (storage / "batch" / "a.txt").exists()
        assert not (storage / "batch" / "b.txt").exists()
        assert (storage / "batch" / "keep.txt").exists()
        assert _list_keys(client, "batch/") == ["batch/keep.txt"]

    def test_quiet_mode_lists_only_errors(self, client, storage):
        _upload(client, "quiet/a.txt")

        resp = _delete_objects(client, _delete_body("quiet/a.txt", ".", quiet=True))

        assert resp.status_code == 200
        assert _deleted(resp.text) == []
        assert _errors(resp.text) == [(".", "InvalidArgument")]
        assert not (storage / "quiet" / "a.txt").exists()

    def test_body_without_namespace(self, client, storage):
        _upload(client, "plain/a.txt")

        resp = _delete_objects(client, _delete_body("plain/a.txt", namespaced=False))

        assert resp.status_code == 200
        assert _deleted(resp.text) == ["plain/a.txt"]
        assert not (storage / "plain" / "a.txt").exists()

    def test_root_key_is_an_error_and_keeps_storage(self, client, storage):
        _upload(client, "rootcheck/a.txt")

        resp = _delete_objects(client, _delete_body(".", "rootcheck/.."))

        assert resp.status_code == 200
        assert _errors(resp.text) == [(".", "InvalidArgument"), ("rootcheck/..", "InvalidArgument")]
        assert (storage / "rootcheck" / "a.txt").exists()

    def test_trailing_slash_path(self, client, storage):
        _upload(client, "slash/a.txt")

        resp = _delete_objects(client, _delete_body("slash/a.txt"), path="/storage/")

        assert resp.status_code == 200
        assert _deleted(resp.text) == ["slash/a.txt"]
        assert not (storage / "slash" / "a.txt").exists()

    @pytest.mark.parametrize("body", [
        b"not xml",
        b"<Other><Object><Key>a</Key></Object></Other>",
        f"<Delete {NS}/>".encode(),
        f"<Delete {NS}><Object><VersionId>1</VersionId></Object></Delete>".encode(),
    ])
    def test_malformed_body_is_400(self, client, body):
        resp = _delete_objects(client, body)

        assert resp.status_code == 400
        assert "<Code>MalformedXML</Code>" in resp.text

    def test_more_than_1000_keys_is_400(self, client):
        resp = _delete_objects(client, _delete_body(*(f"many/{i}" for i in range(1001))))

        assert resp.status_code == 400
        assert "<Code>MalformedXML</Code>" in resp.text

    def test_wrong_content_md5_deletes_nothing(self, client, storage):
        _upload(client, "md5/a.txt")
        wrong = base64.b64encode(hashlib.md5(b"other").digest()).decode()

        resp = _delete_objects(client, _delete_body("md5/a.txt"), extra_headers={"Content-MD5": wrong})

        assert resp.status_code == 400
        assert "<Code>BadDigest</Code>" in resp.text
        assert (storage / "md5" / "a.txt").exists()

    def test_unsigned_request_is_rejected(self, client, storage):
        _upload(client, "unsigned/a.txt")

        resp = client.post("/storage?delete", content=_delete_body("unsigned/a.txt"))

        assert resp.status_code == 403
        assert (storage / "unsigned" / "a.txt").exists()

    def test_post_without_delete_is_400(self, client):
        url, headers = _sign("POST", "/storage")

        resp = client.post(url, headers=headers)

        assert resp.status_code == 400
        assert "<Code>InvalidArgument</Code>" in resp.text


class TestDeleteBucket:
    def test_with_files_is_409_bucket_not_empty(self, client, storage):
        _upload(client, "bucket/a.txt")
        url, headers = _sign("DELETE", "/storage")

        resp = client.delete(url, headers=headers)

        assert resp.status_code == 409
        assert "<Code>BucketNotEmpty</Code>" in resp.text
        assert (storage / "bucket" / "a.txt").exists()

    def test_without_files_is_403_and_keeps_storage(self, client, storage):
        _upload(client, "emptying/a.txt")
        keys = _list_keys(client)
        assert _delete_objects(client, _delete_body(*keys)).status_code == 200
        assert _list_keys(client) == []
        url, headers = _sign("DELETE", "/storage")

        resp = client.delete(url, headers=headers)

        assert resp.status_code == 403
        assert "<Code>AccessDenied</Code>" in resp.text
        assert storage.is_dir()
        assert _put(client, "/storage/after-delete-bucket.txt", b"x").status_code == 200

    def test_unsigned_request_is_rejected(self, client, storage):
        _upload(client, "bucket/b.txt")

        resp = client.delete("/storage")

        assert resp.status_code == 403
        assert (storage / "bucket" / "b.txt").exists()


class TestMethodNotAllowed:
    def test_s3_request_gets_xml(self, client):
        url, headers = _sign("PATCH", "/storage")

        resp = client.patch(url, headers=headers)

        assert resp.status_code == 405
        assert resp.headers["content-type"].startswith("application/xml")
        assert "<Code>MethodNotAllowed</Code>" in resp.text
        assert "allow" in resp.headers

    def test_other_request_gets_json(self, client):
        resp = client.patch("/storage")

        assert resp.status_code == 405
        assert resp.json() == {"detail": "Method Not Allowed"}
