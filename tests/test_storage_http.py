"""
Delete, make a folder, move and copy over HTTP, now that every protocol goes
through StorageService (issue #36, step 2). Covers bugs the shared rules fix:

- WebDAV MOVE/COPY with Overwrite: T onto an existing folder nested the source
  inside it, and left the replaced files' rows behind.
- WebDAV MOVE onto an existing file clashed on the destination row.
- WebDAV COPY of a folder indexed only the folder, and a copied file got no MD5.
- Moving a folder left its thumbnails at the old path.
- REST mkdir onto a file, and moving a folder into itself, answered 500.
- Copies ran on the event loop and stalled every other request.
"""

import base64
import hashlib
import re
import shutil
import threading
import time

import pytest
from fastapi.testclient import TestClient

import pythowncloud.db as db
from pythowncloud.config import settings
from pythowncloud.passwords import hash_password
from test_s3_uploads import S3_ACCESS_KEY, S3_SECRET_KEY, _sign

API_KEY = "storage-http-key"
PASSWORD = "storage-http-password"
REST = {"X-API-Key": API_KEY}
BASIC = {"Authorization": "Basic " + base64.b64encode(f"admin:{PASSWORD}".encode()).decode()}


@pytest.fixture(scope="module")
def storage(tmp_path_factory):
    return tmp_path_factory.mktemp("storage-http")


@pytest.fixture(scope="module")
def client(storage, tmp_path_factory):
    import pythowncloud.main as main
    import pythowncloud.infrastructure.fast_api as fast_api

    async def no_scan(container=None):
        return {}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "storage_path", str(storage))
        mp.setattr(settings, "db_path_dir", str(tmp_path_factory.mktemp("storage-http-db")))
        mp.setattr(settings, "thumbnails_dir", str(tmp_path_factory.mktemp("storage-http-thumbs")))
        mp.setattr(settings, "api_key", API_KEY)
        mp.setattr(settings, "login_password_hash", hash_password(PASSWORD))
        mp.setattr(settings, "s3_access_key", S3_ACCESS_KEY)
        mp.setattr(settings, "s3_secret_key", S3_SECRET_KEY)
        mp.setattr(fast_api, "run_scan", no_scan)
        with TestClient(main.app) as test_client:
            assert test_client.post("/login", data={"password": PASSWORD},
                                    follow_redirects=False).status_code == 303
            yield test_client


def _put(client, path, body=b"x"):
    assert client.put(f"/files/{path}", content=body, headers=REST).status_code == 200


def _dav(client, method, path, dest=None, overwrite="T"):
    headers = dict(BASIC)
    if dest is not None:
        headers.update({"Destination": f"http://testserver/dav/{dest}", "Overwrite": overwrite})
    return client.request(method, f"/dav/{path}", headers=headers)


def _rows(client, prefix):
    return sorted(r["path"] for r in client.portal.call(db.list_all_under, prefix))


def _row(client, path):
    return client.portal.call(db.get_file_row, path)


def _listings(client, folder):
    """The names in a folder as REST, browse, WebDAV and S3 list them."""
    rest = sorted(i["name"] for i in client.get(f"/files/{folder}/", headers=REST).json()["items"])
    page = client.get(f"/browse/{folder}/").text
    browse = sorted(re.findall(r'data-name="([^"]+)"', page)) or []
    browse = sorted(set(browse))
    dav = client.request("PROPFIND", f"/dav/{folder}/", headers={**BASIC, "Depth": "1"}).text
    hrefs = re.findall(r"<D:href>([^<]+)</D:href>", dav)[1:]
    dav_names = sorted(h.rstrip("/").rsplit("/", 1)[-1] for h in hrefs)
    url, headers = _sign("GET", "/storage", [("delimiter", "/"), ("list-type", "2"), ("prefix", f"{folder}/")])
    xml = client.get(url, headers=headers).text
    s3 = sorted(k.rstrip("/").rsplit("/", 1)[-1] for k in re.findall(r"<(?:Key|Prefix)>([^<]+)</", xml)
                if k != f"{folder}/")
    return {"rest": rest, "browse": browse, "webdav": dav_names, "s3": s3}


def _agree(client, folder, expected):
    listings = _listings(client, folder)
    assert listings == {name: sorted(expected) for name in listings}


class TestWebDAVOverwrite:
    def test_move_onto_existing_folder_replaces_it(self, client, storage):
        _put(client, "mv1/src/new.txt")
        _put(client, "mv1/dst/old.txt")

        assert _dav(client, "MOVE", "mv1/src", "mv1/dst").status_code == 201

        assert (storage / "mv1/dst/new.txt").exists()
        assert not (storage / "mv1/dst/src").exists() and not (storage / "mv1/dst/old.txt").exists()
        assert _rows(client, "mv1") == ["mv1/dst/new.txt"]
        _agree(client, "mv1", ["dst"])
        _agree(client, "mv1/dst", ["new.txt"])

    def test_move_onto_existing_file_leaves_one_row(self, client):
        _put(client, "mv2/a.txt", b"from a")
        _put(client, "mv2/b.txt", b"from b")

        assert _dav(client, "MOVE", "mv2/a.txt", "mv2/b.txt").status_code == 201

        assert _rows(client, "mv2") == ["mv2/b.txt"]
        assert _row(client, "mv2/b.txt")["md5"] == hashlib.md5(b"from a").hexdigest()
        _agree(client, "mv2", ["b.txt"])

    def test_copy_onto_existing_folder_replaces_it(self, client, storage):
        _put(client, "cp1/src/new.txt")
        _put(client, "cp1/dst/old.txt")

        assert _dav(client, "COPY", "cp1/src", "cp1/dst").status_code == 201

        assert sorted(p.name for p in (storage / "cp1/dst").iterdir()) == ["new.txt"]
        assert _rows(client, "cp1") == ["cp1/dst/new.txt", "cp1/src/new.txt"]

    def test_overwrite_f_is_refused(self, client):
        _put(client, "cp2/a.txt")
        _put(client, "cp2/b.txt")
        assert _dav(client, "COPY", "cp2/a.txt", "cp2/b.txt", overwrite="F").status_code == 412


class TestWebDAVCopy:
    def test_folder_contents_are_listed_at_once(self, client):
        _put(client, "cp3/src/deep/f.txt", b"deep file")

        assert _dav(client, "COPY", "cp3/src", "cp3/copy").status_code == 201

        _agree(client, "cp3/copy", ["deep"])
        _agree(client, "cp3/copy/deep", ["f.txt"])
        assert _row(client, "cp3/copy/deep/f.txt")["md5"] == hashlib.md5(b"deep file").hexdigest()

    def test_copied_file_has_an_md5(self, client):
        _put(client, "cp4/a.txt", b"etag me")
        assert _dav(client, "COPY", "cp4/a.txt", "cp4/b.txt").status_code == 201
        row = _row(client, "cp4/b.txt")
        assert row["md5"] == hashlib.md5(b"etag me").hexdigest()
        assert row["checksum"] == hashlib.sha256(b"etag me").hexdigest()


@pytest.mark.parametrize("protocol", ["rest", "webdav"])
def test_folder_move_moves_its_thumbnails(client, storage, protocol):
    src, dst = f"th-{protocol}/src", f"th-{protocol}/dst"
    (storage / src / "sub").mkdir(parents=True)
    (storage / src / "sub/p.jpg").write_bytes(b"not really a jpeg")
    thumb = settings.thumbnails_path / src / "sub/p.jpg.webp"
    thumb.parent.mkdir(parents=True)
    thumb.write_bytes(b"webp")

    if protocol == "rest":
        resp = client.post("/files/move", json={"source": src, "destination": dst}, headers=REST)
        assert resp.status_code == 200
    else:
        assert _dav(client, "MOVE", src, dst).status_code == 201

    assert (settings.thumbnails_path / dst / "sub/p.jpg.webp").read_bytes() == b"webp"
    assert not thumb.exists()


def test_rest_mkdir_onto_a_file_is_409(client):
    _put(client, "mk/file.txt")
    assert client.post("/mkdir/mk/file.txt", headers=REST).status_code == 409


def test_mkcol_onto_a_file_is_405(client):
    _put(client, "mk2/file.txt")
    assert _dav(client, "MKCOL", "mk2/file.txt").status_code == 405


@pytest.mark.parametrize("protocol", ["rest", "webdav"])
def test_moving_a_folder_into_itself_is_refused(client, storage, protocol):
    _put(client, f"self-{protocol}/a/f.txt")
    if protocol == "rest":
        resp = client.post("/files/move", headers=REST,
                           json={"source": f"self-{protocol}/a", "destination": f"self-{protocol}/a/b"})
    else:
        resp = _dav(client, "MOVE", f"self-{protocol}/a", f"self-{protocol}/a/b")
    assert resp.status_code == 403
    assert (storage / f"self-{protocol}/a/f.txt").exists()


def test_s3_delete_of_a_folder_key_removes_its_contents(client, storage):
    _put(client, "s3del/folder/f.txt")
    url, headers = _sign("DELETE", "/storage/s3del/folder")
    assert client.delete(url, headers=headers).status_code == 204
    assert not (storage / "s3del/folder").exists()
    assert _rows(client, "s3del") == []


def test_rest_delete_and_move_agree_everywhere(client):
    _put(client, "agree/a.txt")
    _put(client, "agree/b.txt")
    _put(client, "agree/sub/c.txt")
    assert client.delete("/files/agree/a.txt", headers=REST).status_code == 200
    assert client.post("/files/move", headers=REST,
                       json={"source": "agree/sub", "destination": "agree/moved"}).status_code == 200
    _agree(client, "agree", ["b.txt", "moved"])
    _agree(client, "agree/moved", ["c.txt"])
    assert client.delete("/dirs/agree/moved", headers=REST).status_code == 200
    _agree(client, "agree", ["b.txt"])


def test_a_slow_copy_does_not_stall_other_requests(client, monkeypatch):
    """The copy runs in a worker thread: /health answers while it is still copying."""
    import pythowncloud.infrastructure.repositories.local_disk as local_disk

    started = threading.Event()
    real_copy2 = shutil.copy2

    def slow_copy2(src, dst, *args, **kwargs):
        started.set()
        time.sleep(1.0)
        return real_copy2(src, dst, *args, **kwargs)

    monkeypatch.setattr(local_disk.shutil, "copy2", slow_copy2)
    _put(client, "slow/a.txt")
    result = {}
    copier = threading.Thread(
        target=lambda: result.setdefault("resp", _dav(client, "COPY", "slow/a.txt", "slow/b.txt"))
    )
    copier.start()
    assert started.wait(5)

    t0 = time.monotonic()
    assert client.get("/health").status_code == 200
    elapsed = time.monotonic() - t0

    copier.join(5)
    assert result["resp"].status_code == 201
    assert elapsed < 0.5


def test_s3_copy_onto_a_folder_key_keeps_the_folder(client, storage):
    _put(client, "s3cp/photos/one.txt")
    _put(client, "s3cp/a.txt")
    url, headers = _sign("PUT", "/storage/s3cp/photos")
    headers["x-amz-copy-source"] = "storage/s3cp/a.txt"
    resp = client.put(url, headers=headers)
    assert resp.status_code == 400
    assert (storage / "s3cp/photos/one.txt").exists()
    assert _rows(client, "s3cp/photos") == ["s3cp/photos/one.txt"]


def test_move_onto_a_symlink_to_itself_keeps_the_file(client, storage):
    _put(client, "link/real.txt", b"precious")
    (storage / "link/alias.txt").symlink_to(storage / "link/real.txt")

    moved = _dav(client, "MOVE", "link/real.txt", "link/alias.txt")
    copied = _dav(client, "COPY", "link/alias.txt", "link/real.txt")

    assert (moved.status_code, copied.status_code) == (201, 201)
    assert (storage / "link/real.txt").read_bytes() == b"precious"
