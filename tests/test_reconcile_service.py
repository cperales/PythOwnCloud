"""
ReconcileService (the scan) against the in-memory adapters: no HTTP, no disk,
no database.
"""

import asyncio
import hashlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from pythowncloud.application.services import ReconcileService
from pythowncloud.domain.entities import Folder, StoredFile
from pythowncloud.domain.events import IndexReconciled
from pythowncloud.domain.repositories import ThumbnailResult
from pythowncloud.infrastructure.repositories.memory import (
    InMemoryBlobStore,
    InMemoryFileIndex,
    InMemoryThumbnails,
)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


class RecordingBus:
    def __init__(self):
        self.events = []

    async def publish(self, event):
        self.events.append(event)


def _stored(path, size=1, modified_at=T0):
    return StoredFile(path=path, name=path.rsplit("/", 1)[-1], size=size, modified_at=modified_at)


@pytest.fixture
def service():
    blobs = InMemoryBlobStore()
    blobs.add_folder("docs", modified_at=T0)
    blobs.add_file("docs/a.txt", content=b"aaa", modified_at=T0)
    blobs.add_file("photo.jpg", content=b"jpg", modified_at=T0)
    return ReconcileService(InMemoryFileIndex(), blobs, InMemoryThumbnails(), RecordingBus())


def run(service, **options):
    return asyncio.run(service.run(**options))


def test_indexes_files_and_folders_with_checksums_and_thumbnails(service):
    counts = run(service, hash_workers=2, thumb_workers=2, queue_size=1)

    assert counts == {
        "scanned": 3, "updated": 3, "deleted": 0, "thumbnails": 1, "thumbnail_failures": 0,
        "orphans": 0, "errors": 0,
    }
    entries = service.index.entries
    assert entries["docs"] == Folder(path="docs", name="docs", modified_at=T0)
    assert (entries["docs/a.txt"].size, entries["docs/a.txt"].extension) == (3, "txt")
    assert len(entries["docs/a.txt"].checksum) == 64 and len(entries["docs/a.txt"].md5) == 32
    assert service.events.events == [IndexReconciled()]


class FixedThumbnails(InMemoryThumbnails):
    """Thumbnails whose generate() gives a set result for some paths (issue #44)."""

    def __init__(self, results):
        super().__init__()
        self.results = results

    async def generate(self, path):
        result = self.results.get(path, ThumbnailResult.MADE)
        if result is ThumbnailResult.MADE:
            self.existing.add(path)
        return result


def test_thumbnail_failures_are_counted_apart_from_errors():
    blobs = InMemoryBlobStore()
    for name in ("bad.jpg", "song.jpg", "ok.jpg"):
        blobs.add_file(name, content=name.encode(), modified_at=T0)
    thumbs = FixedThumbnails({"bad.jpg": ThumbnailResult.FAILED, "song.jpg": ThumbnailResult.NONE})
    service = ReconcileService(InMemoryFileIndex(), blobs, thumbs, RecordingBus())

    counts = run(service)

    assert (counts["thumbnails"], counts["thumbnail_failures"], counts["errors"]) == (1, 1, 0)
    assert len(service.index.entries) == 3


def test_unchanged_files_are_left_alone(service):
    run(service)

    assert run(service)["updated"] == 0


def test_missing_md5_is_backfilled_once(service):
    run(service)
    indexed = service.index.entries["docs/a.txt"]
    service.index.put(replace(indexed, md5=""))

    assert run(service)["updated"] == 1
    assert service.index.entries["docs/a.txt"] == indexed
    assert run(service)["updated"] == 0


def test_missing_md5_is_not_backfilled_over_damaged_contents(service, caplog):
    run(service)
    row = replace(service.index.entries["docs/a.txt"], md5="", checksum=hashlib.sha256(b"was").hexdigest())
    service.index.put(row)

    counts = run(service)

    assert (counts["updated"], counts["errors"], counts["deleted"]) == (0, 1, 0)
    assert service.index.entries["docs/a.txt"] == row
    assert "docs/a.txt" in caplog.text


def test_multipart_md5_is_kept(service):
    run(service)
    row = replace(service.index.entries["docs/a.txt"], md5="0" * 32 + "-2")
    service.index.put(row)

    assert run(service)["updated"] == 0
    assert service.index.entries["docs/a.txt"] == row


def test_changed_file_is_indexed_again(service):
    run(service)
    service.blobs.add_file("docs/a.txt", content=b"longer", modified_at=T0 + timedelta(1))

    assert run(service)["updated"] == 1
    assert service.index.entries["docs/a.txt"].size == 6


def test_removes_stale_hidden_and_root_rows_and_orphan_thumbnails(service):
    service.blobs.add_file(".hidden/x.txt", content=b"x")
    for path in ("gone.txt", ".hidden/x.txt", "."):
        service.index.put(_stored(path))
    service.thumbnails.existing.update({"gone.jpg", "photo.jpg"})

    counts = run(service)

    assert sorted(service.index.entries) == ["docs", "docs/a.txt", "photo.jpg"]
    assert (counts["deleted"], counts["orphans"]) == (3, 1)
    assert service.thumbnails.existing == {"photo.jpg"}


def test_files_added_during_the_scan_stay(service):
    """An upload can land after the walk passed: it must not be taken for stale."""
    blobs, index = service.blobs, service.index
    real_hash = blobs.hash

    async def upload_meanwhile(path):
        if "new.jpg" not in blobs.files:
            blobs.add_file("new.jpg", content=b"new")
            index.put(_stored("new.jpg", size=3))
            service.thumbnails.existing.add("new.jpg")
        return await real_hash(path)

    blobs.hash = upload_meanwhile
    counts = run(service)

    assert "new.jpg" in index.entries
    assert "new.jpg" in service.thumbnails.existing
    assert (counts["deleted"], counts["orphans"]) == (0, 0)


def test_file_changed_while_hashing_is_not_overwritten(service):
    """The scan's size and checksum are of the old contents: the upload's row wins."""
    blobs, index = service.blobs, service.index
    newer = _stored("docs/a.txt", size=9, modified_at=T0 + timedelta(1))
    real_hash = blobs.hash

    async def overwrite_meanwhile(path):
        digests = await real_hash(path)
        if path == "docs/a.txt":
            blobs.add_file(path, size=9, modified_at=newer.modified_at)
            index.put(newer)
        return digests

    blobs.hash = overwrite_meanwhile
    run(service)

    assert index.entries["docs/a.txt"] == newer


def test_file_deleted_during_the_scan_is_no_error(service):
    real_walk = service.blobs.walk

    def walk():
        yield "ghost.txt"
        yield from real_walk()

    service.blobs.walk = walk

    assert run(service)["errors"] == 0
    assert "ghost.txt" not in service.index.entries


def test_failed_walk_removes_nothing_and_still_announces_itself(service):
    service.index.put(_stored("gone.txt"))

    def walk():
        yield "docs"
        raise OSError("disk gone")

    service.blobs.walk = walk

    with pytest.raises(OSError):
        run(service)
    assert "gone.txt" in service.index.entries
    assert service.events.events == [IndexReconciled()]


def test_upload_during_the_second_walk_stays(service):
    service.index.put(_stored("gone.txt"))
    real_walk, walks = service.blobs.walk, []

    def walk():
        walks.append(1)
        found = list(real_walk())
        if len(walks) == 2:  # lands after this walk has passed
            service.blobs.add_file("late.txt", content=b"l")
            service.index.put(_stored("late.txt"))
        yield from found

    service.blobs.walk = walk
    run(service)

    assert "late.txt" in service.index.entries
    assert "gone.txt" not in service.index.entries


def test_folder_deleted_while_being_indexed_does_not_come_back(service):
    real_get = service.index.get

    async def delete_meanwhile(path):
        if path == "docs":
            await service.blobs.delete("docs")
        return await real_get(path)

    service.index.get = delete_meanwhile
    run(service)

    assert "docs" not in service.index.entries
