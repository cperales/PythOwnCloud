"""
Filesystem scanner (scanner.run_scan):
- indexes files and directories, skips hidden paths, drops stale rows
- generates thumbnails with up to thumb_max_concurrent ffmpeg jobs at once,
  never more, and the walk does not wait for each thumbnail
- a failing item is counted as an error and does not hang the scan
- scan_hash_workers > 1 indexes the same rows as a single worker
- GET /api/scan reports the status and the last scan's summary
"""

import asyncio
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import pythowncloud.db as db
import pythowncloud.scanner as scanner
import pythowncloud.thumbnails as thumbnails
from pythowncloud.config import settings
from pythowncloud.domain.repositories import ThumbnailResult
from pythowncloud.infrastructure.repositories import local_disk

API_KEY = "scanner-key"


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


def _make_files(root, names):
    for name in names:
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(name.encode())


class FakeThumbnailer:
    """Stands in for generate_thumbnail: records how many run at once."""

    def __init__(self, delay=0.02, fail_on=(), results=None):
        self.delay = delay
        self.fail_on = set(fail_on)
        self.results = results or {}  # file name -> ThumbnailResult (default MADE)
        self.running = 0
        self.peak = 0
        self.done = []

    async def __call__(self, source, dest, ext):
        if source.name in self.fail_on:
            raise RuntimeError("boom")
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.running -= 1
        self.done.append(source.name)
        return self.results.get(source.name, ThumbnailResult.MADE)


def _scan(*, before=None):
    """Open a DB, optionally run ``before``, scan, return (result, paths in DB)."""

    async def go():
        await db.create_pool()
        try:
            await db.init_schema()
            if before:
                await before()
            result = await asyncio.wait_for(scanner.run_scan(), timeout=30)
            cursor = await db.get_pool().execute("SELECT path FROM files")
            paths = {row[0] for row in await cursor.fetchall()}
            return result, paths
        finally:
            await db.close_pool()

    return asyncio.run(go())


def test_indexes_files_skips_hidden_and_drops_stale(storage, monkeypatch):
    monkeypatch.setattr(thumbnails, "generate_thumbnail", FakeThumbnailer())
    _make_files(storage, ["a.txt", "sub/b.txt", ".hidden/c.txt", "sub/.d.txt"])

    async def add_stale_row():
        await db.upsert_file(
            path="gone.txt", filename="gone.txt", extension="txt", size=1,
            checksum="x", is_dir=False, modified_at=datetime.now(timezone.utc),
            md5="y",
        )

    result, paths = _scan(before=add_stale_row)

    assert paths == {"a.txt", "sub", "sub/b.txt"}
    assert result["scanned"] == 3
    assert result["updated"] == 3
    assert result["deleted_from_db"] == 1
    assert result["errors"] == 0
    assert "duration_seconds" in result


def test_thumbnails_run_in_parallel_up_to_the_limit(storage, monkeypatch):
    fake = FakeThumbnailer(delay=0.05)
    monkeypatch.setattr(thumbnails, "generate_thumbnail", fake)
    monkeypatch.setattr(settings, "thumb_max_concurrent", 3)
    names = [f"img{i:02d}.jpg" for i in range(12)]
    _make_files(storage, names)

    result, _ = _scan()

    assert fake.peak == 3
    assert sorted(fake.done) == names
    assert result["thumbnails_generated"] == 12


def test_single_thumbnail_slot_never_overlaps(storage, monkeypatch):
    fake = FakeThumbnailer()
    monkeypatch.setattr(thumbnails, "generate_thumbnail", fake)
    monkeypatch.setattr(settings, "thumb_max_concurrent", 1)
    _make_files(storage, [f"img{i}.jpg" for i in range(5)])

    _scan()

    assert fake.peak == 1
    assert len(fake.done) == 5


def test_more_files_than_the_queue_holds(storage, monkeypatch):
    fake = FakeThumbnailer(delay=0)
    monkeypatch.setattr(thumbnails, "generate_thumbnail", fake)
    monkeypatch.setattr(scanner, "_QUEUE_MAXSIZE", 4)
    _make_files(storage, [f"img{i:02d}.jpg" for i in range(30)])

    result, paths = _scan()

    assert len(paths) == 30
    assert len(fake.done) == 30
    assert result["errors"] == 0


def test_failing_thumbnail_is_counted_and_scan_finishes(storage, monkeypatch):
    fake = FakeThumbnailer(fail_on={"bad.jpg"})
    monkeypatch.setattr(thumbnails, "generate_thumbnail", fake)
    monkeypatch.setattr(scanner, "_QUEUE_MAXSIZE", 2)
    monkeypatch.setattr(settings, "thumb_max_concurrent", 1)
    _make_files(storage, ["bad.jpg"] + [f"ok{i}.jpg" for i in range(6)])

    result, paths = _scan()

    assert result["errors"] == 1
    assert result["thumbnails_generated"] == 6
    assert "bad.jpg" in paths


def test_thumbnail_failures_are_reported_and_nothing_to_show_is_not(storage, monkeypatch, caplog):
    fake = FakeThumbnailer(delay=0, results={
        "broken.jpg": ThumbnailResult.FAILED,
        "corrupt.mp4": ThumbnailResult.FAILED,
        "no-cover.mp3": ThumbnailResult.NONE,
    })
    monkeypatch.setattr(thumbnails, "generate_thumbnail", fake)
    _make_files(storage, ["broken.jpg", "corrupt.mp4", "no-cover.mp3", "ok.jpg"])

    with caplog.at_level("INFO", logger="pythowncloud.scanner"):
        result, paths = _scan()

    assert result["thumbnail_failures"] == 2
    assert result["thumbnails_generated"] == 1
    assert result["errors"] == 0
    assert len(paths) == 4
    assert "thumbs=1 thumb_failures=2 errors=0" in caplog.text


def test_empty_files_are_not_queued_for_a_thumbnail(storage, monkeypatch):
    fake = FakeThumbnailer(delay=0)
    monkeypatch.setattr(thumbnails, "generate_thumbnail", fake)
    (storage / "empty.jpg").write_bytes(b"")
    _make_files(storage, ["photo.jpg"])

    result, paths = _scan()

    assert fake.done == ["photo.jpg"]
    assert (result["thumbnails_generated"], result["thumbnail_failures"]) == (1, 0)
    assert paths == {"empty.jpg", "photo.jpg"}


def test_failing_entry_is_counted_and_scan_finishes(storage, monkeypatch):
    monkeypatch.setattr(thumbnails, "generate_thumbnail", FakeThumbnailer())
    monkeypatch.setattr(scanner, "_QUEUE_MAXSIZE", 2)
    _make_files(storage, [f"f{i}.txt" for i in range(6)])
    real = local_disk._hash_file

    def flaky(path):
        if path.name == "f3.txt":
            raise ValueError("unreadable")
        return real(path)

    monkeypatch.setattr(local_disk, "_hash_file", flaky)

    result, paths = _scan()

    assert result["errors"] == 1
    assert paths == {f"f{i}.txt" for i in range(6)} - {"f3.txt"}


def test_parallel_hashing_indexes_the_same_rows(storage, monkeypatch):
    monkeypatch.setattr(thumbnails, "generate_thumbnail", FakeThumbnailer(delay=0))
    _make_files(storage, [f"d{i}/f{j}.bin" for i in range(4) for j in range(5)])

    async def rows():
        cursor = await db.get_pool().execute(
            "SELECT path, size, checksum, md5, is_dir FROM files ORDER BY path"
        )
        return [tuple(r) for r in await cursor.fetchall()]

    async def scan_with(workers):
        monkeypatch.setattr(settings, "scan_hash_workers", workers)
        await db.create_pool()
        try:
            await db.init_schema()
            await db.get_pool().execute("DELETE FROM files")
            await db.get_pool().commit()
            await scanner.run_scan()
            return await rows()
        finally:
            await db.close_pool()

    single = asyncio.run(scan_with(1))
    parallel = asyncio.run(scan_with(3))

    assert len(single) == 24
    assert parallel == single


# ─── GET /api/scan ───────────────────────────────────────────────────────────


@pytest.fixture
def client(storage, monkeypatch):
    import pythowncloud.main as main
    import pythowncloud.infrastructure.fast_api as fast_api
    
    async def no_startup_scan(container=None):
        return {}

    monkeypatch.setattr(settings, "api_key", API_KEY)
    monkeypatch.setattr(fast_api, "run_scan", no_startup_scan)
    monkeypatch.setattr(thumbnails, "generate_thumbnail", FakeThumbnailer(delay=0))
    with TestClient(main.app) as test_client:
        yield test_client


def test_scan_status_requires_api_key(client):
    assert client.get("/api/scan").status_code == 401


def test_scan_status_reports_last_scan(client, storage):
    auth = {"X-API-Key": API_KEY}
    _make_files(storage, ["x.jpg", "y.txt"])

    before = client.get("/api/scan", headers=auth).json()
    assert before["status"] == "idle"
    assert before["last_scan"]["result"] == {}  # the (stubbed) startup scan of an empty index

    assert client.post("/api/scan", headers=auth).status_code == 200

    after = client.get("/api/scan", headers=auth).json()
    assert after["status"] == "idle"
    assert after["last_scan"]["finished_at"]
    summary = after["last_scan"]["result"]
    assert summary["scanned"] == 2
    assert summary["thumbnails_generated"] == 1
    assert summary["thumbnail_failures"] == 0
    assert summary["errors"] == 0
