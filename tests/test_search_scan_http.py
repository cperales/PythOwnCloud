"""
Search and scan over HTTP, now that both go through the ports (issue #36,
step 3b). Covers what the scan fixes:

- A file uploaded while a scan ran lost its row and thumbnail at the end of it.
- More files than SQLite takes parameters made the scan fail.
- The walk went into hidden folders.
- Links leading outside storage were indexed, though no download serves them.
"""

import os
import sqlite3
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import pythowncloud.db as db
import pythowncloud.thumbnails as thumbnails
from pythowncloud.config import settings
from pythowncloud.domain.repositories import ThumbnailResult
from pythowncloud.infrastructure.repositories import local_disk

API_KEY = "search-scan-key"
AUTH = {"X-API-Key": API_KEY}


@pytest.fixture
def storage(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(settings, "storage_path", str(data))
    monkeypatch.setattr(settings, "db_path_dir", str(tmp_path / "db"))
    monkeypatch.setattr(settings, "thumbnails_dir", str(tmp_path / "thumbs"))
    monkeypatch.setattr(thumbnails, "_slots", None)
    thumbnails._thumb_exists_cache.clear()
    return data


@pytest.fixture
def client(storage, monkeypatch):
    import pythowncloud.main as main
    import pythowncloud.infrastructure.fast_api as fast_api
    
    async def no_startup_scan(container=None):
        return {}

    async def fake_thumbnail(source, dest, ext):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"webp")
        return ThumbnailResult.MADE

    monkeypatch.setattr(settings, "api_key", API_KEY)
    monkeypatch.setattr(settings, "thumb_idle_seconds", 0)
    monkeypatch.setattr(thumbnails, "generate_thumbnail", fake_thumbnail)
    monkeypatch.setattr(fast_api, "run_scan", no_startup_scan)
    with TestClient(main.app) as test_client:
        yield test_client


def _scan(client):
    assert client.post("/api/scan", headers=AUTH).status_code == 200
    result = client.get("/api/scan", headers=AUTH).json()["last_scan"]["result"]
    assert "error" not in result, result
    return result


def _search(client, **params):
    return client.get("/api/search", params=params, headers=AUTH).json()


def _paths(client):
    return sorted(r["path"] for r in _search(client, limit=1000)["results"])


def test_search_returns_the_stored_rows(client, storage):
    (storage / "trip.2025").mkdir()
    (storage / "trip.2025" / "Sunset.JPG").write_bytes(b"sun")
    _scan(client)

    body = _search(client, q="sunset", extension=".jpg")

    assert body["total"] == 1
    [row] = body["results"]
    assert list(row) == [
        "id", "path", "filename", "extension", "size", "checksum", "is_dir",
        "author", "created_at", "modified_at", "scanned_at", "md5",
    ]
    assert row["path"] == "trip.2025/Sunset.JPG"
    assert (row["is_dir"], row["size"], row["extension"], row["author"]) == (0, 3, "jpg", "admin")
    assert type(row["id"]) is int and type(row["is_dir"]) is int
    assert len(row["checksum"]) == 64 and len(row["md5"]) == 32

    [folder] = _search(client, q="trip", limit=1)["results"]
    assert (folder["is_dir"], folder["size"], folder["extension"]) == (1, 0, None)


def test_upload_during_a_scan_stays_indexed(client, storage, monkeypatch):
    (storage / "old.txt").write_bytes(b"old")
    real = local_disk._hash_file
    uploaded = []

    def upload_meanwhile(path):  # runs in a worker thread, so the server can take the PUT
        if not uploaded:
            uploaded.append(client.put("/files/new.jpg", content=b"new", headers=AUTH))
        return real(path)

    monkeypatch.setattr(local_disk, "_hash_file", upload_meanwhile)
    result = _scan(client)

    assert uploaded[0].status_code == 200
    assert _paths(client) == ["new.jpg", "old.txt"]
    client.portal.call(client.app.state.container.thumbnail_queue.wait_empty)
    assert thumbnails.thumb_path_for("new.jpg").exists()
    assert result["orphan_thumbnails_removed"] == 0


def test_more_files_than_sqlite_takes_parameters(client, storage):
    for i in range(30):
        (storage / f"f{i:02d}.txt").write_bytes(b"x")
    client.portal.call(db.get_pool()._execute, db.get_pool()._conn.setlimit,
                       sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 16)
    _scan(client)
    for i in range(20):
        (storage / f"f{i:02d}.txt").unlink()

    result = _scan(client)

    assert result["deleted_from_db"] == 20
    assert _paths(client) == [f"f{i:02d}.txt" for i in range(20, 30)]


def test_hidden_folders_are_not_entered(client, storage, monkeypatch):
    for name in (".uploads", ".thumbnails", "seen"):
        (storage / name / "sub").mkdir(parents=True, exist_ok=True)
    listed = []
    real = os.scandir

    def spy(path="."):
        listed.append(os.path.relpath(path, storage) if isinstance(path, (str, os.PathLike)) else path)
        return real(path)

    monkeypatch.setattr(os, "scandir", spy)
    _scan(client)

    assert "seen/sub" in listed
    # (the upload cleanup lists .uploads itself, but nothing walks down into it)
    assert not {".uploads/sub", ".thumbnails/sub"} & set(map(str, listed))


def test_links_outside_storage_are_skipped(client, storage, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.jpg").write_bytes(b"secret")
    (storage / "real.txt").write_bytes(b"real")
    (storage / "inside.txt").symlink_to("real.txt")
    (storage / "escape.jpg").symlink_to(outside / "secret.jpg")
    (storage / "escape").symlink_to(outside)
    (storage / "broken").symlink_to("nowhere")

    async def old_row():  # as the previous scanner left it
        await db.upsert_file(path="escape.jpg", filename="escape.jpg", extension="jpg", size=6,
                             checksum="c", is_dir=False,
                             modified_at=datetime.now(timezone.utc), md5="m")

    client.portal.call(old_row)
    result = _scan(client)

    assert _paths(client) == ["inside.txt", "real.txt"]
    assert (result["errors"], result["thumbnails_generated"]) == (0, 0)


def test_scan_drops_a_row_whose_name_changed_case(client, storage):
    """On the exFAT drive of a Pi, "A.txt" still opens after it is renamed to "a.txt":
    the old row must go anyway."""
    (storage / "a.txt").write_bytes(b"a")

    async def old_row():
        await db.upsert_file(path="A.txt", filename="A.txt", extension="txt", size=1,
                             checksum="c", is_dir=False, modified_at=datetime.now(timezone.utc), md5="m")

    client.portal.call(old_row)
    _scan(client)

    assert _paths(client) == ["a.txt"]


def test_missing_storage_removes_nothing(client, storage):
    (storage / "keep.txt").write_bytes(b"k")
    _scan(client)
    storage.rename(storage.with_name("unplugged"))

    assert client.post("/api/scan", headers=AUTH).status_code == 200

    assert "error" in client.get("/api/scan", headers=AUTH).json()["last_scan"]["result"]
    assert _paths(client) == ["keep.txt"]


def test_dangling_link_loses_its_row_and_webp_folders_are_fine(client, storage):
    (storage / "a.txt").write_bytes(b"a")
    (storage / "b.txt").symlink_to("a.txt")
    (storage / "album.webp").mkdir()
    (storage / "album.webp" / "photo.jpg").write_bytes(b"p")
    _scan(client)
    (storage / "a.txt").unlink()

    result = _scan(client)

    assert result["errors"] == 0
    assert _paths(client) == ["album.webp", "album.webp/photo.jpg"]


def test_rest_lists_a_linked_folder_and_normalises_the_path(client, storage):
    (storage / "photos" / "sub").mkdir(parents=True)
    (storage / "photos" / "a.jpg").write_bytes(b"a")
    (storage / "latest").symlink_to("photos")
    _scan(client)

    def listed(url):
        body = client.get(url, headers=AUTH).json()
        return body["path"], sorted(item["path"] for item in body["items"])

    photos = ("photos", ["photos/a.jpg", "photos/sub"])
    assert listed("/files/latest/") == photos
    assert listed("/files/photos//") == photos
    assert listed("/files/photos//sub/") == ("photos/sub", [])
    assert listed("/files/")[0] == "."
