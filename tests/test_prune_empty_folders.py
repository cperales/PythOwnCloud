"""
S3 deletes remove the folders they leave empty (issue #47).

S3 has no folders: a prefix exists only while some key is under it. After
DeleteObject or DeleteObjects, each parent folder that is now empty goes, from
disk, the index and every listing, up to the first one still in use (never the
root). REST, WebDAV and the browser treat folders as real and keep them.
"""

import asyncio
import base64
import hashlib
import os
import re

import pytest
from fastapi.testclient import TestClient

import pythowncloud.infrastructure.repositories.local_disk as local_disk
from pythowncloud.application.services.storage import is_disposable
from pythowncloud.config import settings
from pythowncloud.infrastructure.repositories.local_disk import LocalDiskBlobStore
from pythowncloud.infrastructure.repositories.local_staging import LocalStagedFile
from pythowncloud.passwords import hash_password
from test_s3_uploads import S3_ACCESS_KEY, S3_SECRET_KEY, _put, _sign

API_KEY = "prune-key"
PASSWORD = "prune-password"
REST = {"X-API-Key": API_KEY}
BASIC = {"Authorization": "Basic " + base64.b64encode(f"admin:{PASSWORD}".encode()).decode()}


@pytest.fixture(scope="module")
def storage(tmp_path_factory):
    return tmp_path_factory.mktemp("prune")


@pytest.fixture(scope="module")
def client(storage, tmp_path_factory):
    import pythowncloud.infrastructure.fast_api as fast_api
    import pythowncloud.main as main

    async def no_scan(container=None):
        return {}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "storage_path", str(storage))
        mp.setattr(settings, "db_path_dir", str(tmp_path_factory.mktemp("prune-db")))
        mp.setattr(settings, "thumbnails_dir", str(tmp_path_factory.mktemp("prune-thumbs")))
        mp.setattr(settings, "api_key", API_KEY)
        mp.setattr(settings, "login_password_hash", hash_password(PASSWORD))
        mp.setattr(settings, "s3_access_key", S3_ACCESS_KEY)
        mp.setattr(settings, "s3_secret_key", S3_SECRET_KEY)
        mp.setattr(fast_api, "run_scan", no_scan)
        with TestClient(main.app) as test_client:
            yield test_client


def _upload(client, *keys):
    for key in keys:
        assert _put(client, f"/storage/{key}", b"data").status_code == 200


def _delete_object(client, key):
    url, headers = _sign("DELETE", f"/storage/{key}")
    return client.delete(url, headers=headers)


def _delete_objects(client, *keys):
    objects = "".join(f"<Object><Key>{key}</Key></Object>" for key in keys)
    body = f"<Delete>{objects}</Delete>".encode()
    url, headers = _sign("POST", "/storage", [("delete", "")])
    headers["Content-MD5"] = base64.b64encode(hashlib.md5(body).digest()).decode()
    return client.post(url, content=body, headers=headers)


def _prefixes(client, prefix=""):
    """CommonPrefixes of a delimited S3 listing."""
    url, headers = _sign("GET", "/storage", [("list-type", "2"), ("prefix", prefix), ("delimiter", "/")])
    resp = client.get(url, headers=headers)
    assert resp.status_code == 200
    return re.findall(r"<CommonPrefixes><Prefix>([^<]+)</Prefix>", resp.text)


def _dav_names(client, folder=""):
    resp = client.request("PROPFIND", f"/dav/{folder}", headers={**BASIC, "Depth": "1"})
    assert resp.status_code == 207
    hrefs = re.findall(r"<D:href>([^<]+)</D:href>", resp.text)[1:]
    return sorted(h.rstrip("/").rsplit("/", 1)[-1] for h in hrefs)


def _gone(client, storage, folder):
    assert not (storage / folder).exists()
    assert folder not in _dav_names(client)
    assert client.request("PROPFIND", f"/dav/{folder}/", headers={**BASIC, "Depth": "0"}).status_code == 404
    assert f"{folder}/" not in _prefixes(client)


class TestS3Deletes:
    def test_delete_object_of_every_file_removes_the_empty_folders(self, client, storage):
        keys = ["one/b/c/f1.txt", "one/b/c/f2.txt", "one/b/f3.txt"]
        _upload(client, *keys)
        assert "one/" in _prefixes(client)

        for key in keys:
            assert _delete_object(client, key).status_code == 204

        _gone(client, storage, "one")

    def test_delete_objects_of_every_file_removes_the_empty_folders(self, client, storage):
        keys = ["two/b/c/f1.txt", "two/b/c/f2.txt", "two/b/c/deep/f4.txt"]
        _upload(client, *keys)

        resp = _delete_objects(client, *keys)

        assert resp.status_code == 200
        assert "<Error>" not in resp.text
        _gone(client, storage, "two")

    def test_a_sibling_file_keeps_its_folder(self, client, storage):
        _upload(client, "three/b/c/f.txt", "three/keep.txt")

        assert _delete_object(client, "three/b/c/f.txt").status_code == 204

        assert (storage / "three" / "keep.txt").exists()
        assert not (storage / "three" / "b").exists()
        assert _dav_names(client, "three/") == ["keep.txt"]
        assert _prefixes(client, "three/") == []
        assert "three/" in _prefixes(client)

    def test_folder_key_delete_prunes_its_parents(self, client, storage):
        _upload(client, "four/b/c/f.txt")

        assert _delete_object(client, "four/b/").status_code == 204

        _gone(client, storage, "four")

    def test_os_artefacts_do_not_keep_a_folder(self, client, storage):
        _upload(client, "five/f.txt")
        (storage / "five" / ".DS_Store").write_bytes(b"finder")

        assert _delete_object(client, "five/f.txt").status_code == 204

        _gone(client, storage, "five")

    def test_other_hidden_entries_keep_a_folder(self, client, storage):
        _upload(client, "six/f.txt")
        (storage / "six" / ".poc-staging-abc").write_bytes(b"in progress")

        assert _delete_object(client, "six/f.txt").status_code == 204

        assert (storage / "six" / ".poc-staging-abc").exists()

    def test_missing_key_still_prunes_leftovers(self, client, storage):
        _upload(client, "seven/b/f.txt")
        (storage / "seven" / "b" / "f.txt").unlink()  # gone behind the app's back

        assert _delete_object(client, "seven/b/f.txt").status_code == 204

        _gone(client, storage, "seven")


class TestOtherProtocolsKeepFolders:
    def test_rest_delete_keeps_the_folder(self, client, storage):
        _upload(client, "rest/b/f.txt")

        assert client.delete("/files/rest/b/f.txt", headers=REST).status_code == 200

        assert (storage / "rest" / "b").is_dir()

    def test_webdav_delete_keeps_the_folder(self, client, storage):
        _upload(client, "dav/b/f.txt")

        assert client.request("DELETE", "/dav/dav/b/f.txt", headers=BASIC).status_code == 204

        assert (storage / "dav" / "b").is_dir()


class TestDiskAdapter:
    def _store(self, tmp_path):
        root = tmp_path / "root"
        root.mkdir()
        return root, LocalDiskBlobStore(lambda: root)

    def test_removes_an_empty_folder_and_artefacts(self, tmp_path):
        root, store = self._store(tmp_path)
        (root / "a").mkdir()
        (root / "a" / "Thumbs.db").write_bytes(b"x")

        assert asyncio.run(store.remove_folder_if_empty("a", is_disposable)) == ["Thumbs.db"]
        assert not (root / "a").exists()

    def test_missing_folder_counts_as_gone(self, tmp_path):
        _, store = self._store(tmp_path)
        assert asyncio.run(store.remove_folder_if_empty("nope", is_disposable)) == []

    def test_keeps_a_folder_with_contents(self, tmp_path):
        root, store = self._store(tmp_path)
        (root / "a" / "sub").mkdir(parents=True)
        (root / "a" / ".DS_Store").write_bytes(b"x")

        assert asyncio.run(store.remove_folder_if_empty("a", is_disposable)) is None
        assert (root / "a" / "sub").is_dir()
        assert (root / "a" / ".DS_Store").exists()

    def test_keeps_a_file(self, tmp_path):
        root, store = self._store(tmp_path)
        (root / "f").write_bytes(b"x")
        assert asyncio.run(store.remove_folder_if_empty("f", is_disposable)) is None
        assert (root / "f").exists()

    def test_never_follows_a_link(self, tmp_path):
        root, store = self._store(tmp_path)
        (root / "target").mkdir()
        (root / "link").symlink_to(root / "target")
        (root / "target" / "empty").mkdir()

        assert asyncio.run(store.remove_folder_if_empty("link", is_disposable)) is None
        assert asyncio.run(store.remove_folder_if_empty("link/empty", is_disposable)) is None
        assert (root / "target" / "empty").is_dir()

    def test_upload_wins_when_its_folder_is_pruned_meanwhile(self, tmp_path, monkeypatch):
        root, store = self._store(tmp_path)
        staging = tmp_path / "staging"
        staging.mkdir()
        staged = LocalStagedFile(staging / "upload")
        staged.write_sync(b"payload")

        real = local_disk.finalize_upload_async
        calls = []

        async def pruned_first(temp, target):
            calls.append(target)
            if len(calls) == 1:
                os.rmdir(target.parent)  # an S3 delete pruned it after the mkdir
            await real(temp, target)

        monkeypatch.setattr(local_disk, "finalize_upload_async", pruned_first)
        asyncio.run(store.put(staged, "new/dir/f.txt"))

        assert (root / "new" / "dir" / "f.txt").read_bytes() == b"payload"
        assert len(calls) == 2
