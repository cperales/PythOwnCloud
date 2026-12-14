"""
StorageService (delete, make a folder, move, copy) against the in-memory
adapters: no HTTP, no disk, no database.
"""

import asyncio
import hashlib
import logging
from datetime import datetime, timedelta, timezone

import pytest

from pythowncloud.application.services import StorageService
from pythowncloud.domain.entities import Folder, StoredFile
from pythowncloud.domain.events import EntryCopied, EntryDeleted, EntryMoved, FolderCreated
from pythowncloud.domain.exceptions import (
    AlreadyExists,
    InvalidPath,
    IsAFolder,
    NotAFolder,
    NotFound,
    RootNotAllowed,
)
from pythowncloud.infrastructure.repositories.memory import InMemoryBlobStore, InMemoryFileIndex

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


class RecordingBus:
    def __init__(self):
        self.events = []

    async def publish(self, event):
        self.events.append(event)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def svc():
    """docs/ holds a.txt (indexed, with checksums) and sub/b.txt; top.txt is at the root."""
    index, blobs = InMemoryFileIndex(), InMemoryBlobStore()
    for path, content in (("docs/a.txt", b"aaa"), ("docs/sub/b.txt", b"bb"), ("top.txt", b"t")):
        blobs.add_file(path, modified_at=T0, content=content)
        index.put(StoredFile(
            path=path, name=path.rsplit("/", 1)[-1], size=len(content), modified_at=T0,
            checksum=hashlib.sha256(content).hexdigest(), md5=hashlib.md5(content).hexdigest(),
        ))
    for folder in ("docs", "docs/sub"):
        blobs.add_folder(folder, modified_at=T0)
        index.put(Folder(path=folder, name=folder.rsplit("/", 1)[-1], modified_at=T0))
    return StorageService(index, blobs, RecordingBus())


def _indexed(svc):
    return sorted(svc.index.entries)


class TestDelete:
    def test_file(self, svc):
        entry = run(svc.delete("/top.txt"))
        assert entry.path == "top.txt" and entry.size == 1
        assert "top.txt" not in svc.blobs.files and "top.txt" not in svc.index.entries
        assert svc.events.events == [EntryDeleted("top.txt", is_dir=False)]

    def test_folder_with_everything_in_it(self, svc):
        run(svc.delete("docs"))
        assert _indexed(svc) == ["top.txt"]
        assert list(svc.blobs.files) == ["top.txt"]
        assert svc.events.events == [EntryDeleted("docs", is_dir=True)]

    def test_only_file_refuses_a_folder(self, svc):
        with pytest.raises(IsAFolder):
            run(svc.delete("docs", only="file"))
        assert "docs/a.txt" in svc.blobs.files

    def test_only_folder_refuses_a_file(self, svc):
        with pytest.raises(NotAFolder):
            run(svc.delete("top.txt", only="folder"))

    def test_missing(self, svc):
        with pytest.raises(NotFound):
            run(svc.delete("nope.txt"))

    def test_missing_ok_removes_a_stale_row(self, svc):
        svc.index.put(StoredFile(path="stale.txt", name="stale.txt", size=1, modified_at=T0))
        assert run(svc.delete("stale.txt", missing_ok=True)) is None
        assert "stale.txt" not in svc.index.entries

    @pytest.mark.parametrize("path", ["", "/", ".", "docs/.."])
    def test_root_refused(self, svc, path):
        with pytest.raises(RootNotAllowed):
            run(svc.delete(path))
        assert len(svc.blobs.files) == 3


class TestMakeFolder:
    def test_creates_and_indexes(self, svc):
        folder = run(svc.make_folder("new/deep"))
        assert folder.path == "new/deep"
        assert "new/deep" in svc.index.entries
        assert svc.events.events == [FolderCreated("new/deep")]

    def test_without_parents_needs_the_parent(self, svc):
        with pytest.raises(NotFound):
            run(svc.make_folder("new/deep", parents=False))

    def test_file_in_the_way(self, svc):
        with pytest.raises(AlreadyExists):
            run(svc.make_folder("top.txt"))
        with pytest.raises(NotAFolder):
            run(svc.make_folder("top.txt/x"))

    def test_existing_folder_is_fine(self, svc):
        assert run(svc.make_folder("docs")).path == "docs"

    def test_root_gets_no_row(self, svc):
        assert run(svc.make_folder("/")).path == ""
        assert "" not in svc.index.entries and svc.events.events == []


class TestMove:
    def test_folder_moves_its_rows(self, svc):
        run(svc.move("docs", "archive/docs"))
        assert _indexed(svc) == ["archive/docs", "archive/docs/a.txt", "archive/docs/sub",
                                 "archive/docs/sub/b.txt", "top.txt"]
        assert "archive/docs/sub/b.txt" in svc.blobs.files
        assert svc.events.events == [EntryMoved("docs", "archive/docs", is_dir=True)]

    def test_same_path(self, svc):
        assert run(svc.move("top.txt", "/top.txt/")) is None
        assert svc.events.events == []

    def test_existing_destination(self, svc):
        with pytest.raises(AlreadyExists):
            run(svc.move("top.txt", "docs/a.txt"))

    def test_overwrite_deletes_the_destination_first(self, svc):
        run(svc.move("top.txt", "docs", overwrite=True))
        assert _indexed(svc) == ["docs"]
        assert isinstance(svc.index.entries["docs"], StoredFile)
        assert svc.events.events == [
            EntryDeleted("docs", is_dir=True),
            EntryMoved("top.txt", "docs", is_dir=False),
        ]

    def test_folder_into_itself(self, svc):
        with pytest.raises(InvalidPath):
            run(svc.move("docs", "docs/sub/docs"))

    def test_replace_a_folder_with_its_own_child(self, svc):
        with pytest.raises(InvalidPath):
            run(svc.move("docs/sub", "docs", overwrite=True))
        assert "docs/a.txt" in svc.blobs.files

    def test_missing_source(self, svc):
        with pytest.raises(NotFound):
            run(svc.move("nope", "x"))

    def test_stale_destination_rows_do_not_clash(self, svc):
        svc.index.put(StoredFile(path="moved.txt", name="moved.txt", size=9, modified_at=T0))
        run(svc.move("top.txt", "moved.txt"))
        assert svc.index.entries["moved.txt"].size == 1


class TestCopy:
    def test_file_reuses_indexed_checksums(self, svc):
        async def must_not_hash(path):
            raise AssertionError("hashed although the index had the checksums")
        svc.blobs.hash = must_not_hash

        copy = run(svc.copy("top.txt", "copy.txt"))
        assert copy.md5 == hashlib.md5(b"t").hexdigest()
        assert svc.index.entries["copy.txt"] == copy
        assert svc.events.events == [EntryCopied("top.txt", "copy.txt", is_dir=False)]

    def test_file_is_hashed_when_the_index_is_stale(self, svc):
        svc.blobs.add_file("top.txt", modified_at=T0 + timedelta(hours=1), content=b"changed")
        copy = run(svc.copy("top.txt", "copy.txt"))
        assert copy.md5 == hashlib.md5(b"changed").hexdigest()

    def test_folder_brings_its_rows(self, svc):
        run(svc.copy("docs", "backup"))
        assert {"backup", "backup/a.txt", "backup/sub", "backup/sub/b.txt"} <= set(svc.index.entries)
        assert svc.index.entries["backup/sub/b.txt"].md5 == hashlib.md5(b"bb").hexdigest()
        assert "docs/a.txt" in svc.index.entries

    def test_only_file_refuses_a_folder(self, svc):
        with pytest.raises(IsAFolder):
            run(svc.copy("docs", "x", only="file"))

    def test_onto_itself_only_sets_the_time(self, svc):
        later = T0 + timedelta(days=2)
        copy = run(svc.copy("top.txt", "top.txt", modified_at=later))
        assert copy.modified_at == later and copy.md5 == hashlib.md5(b"t").hexdigest()

    def test_overwrite(self, svc):
        with pytest.raises(AlreadyExists):
            run(svc.copy("top.txt", "docs"))
        run(svc.copy("top.txt", "docs", overwrite=True))
        assert _indexed(svc) == ["docs", "top.txt"]

    def test_folder_into_itself(self, svc):
        with pytest.raises(InvalidPath):
            run(svc.copy("docs", "docs/sub/again"))


def test_index_failure_is_logged_and_the_change_stands(svc, caplog):
    async def broken(path):
        raise RuntimeError("database is locked")
    svc.index.delete = broken

    with caplog.at_level(logging.WARNING, logger="pythowncloud.application.services.storage"):
        run(svc.delete("top.txt"))
    assert "top.txt" not in svc.blobs.files
    assert "next scan" in caplog.text
    assert svc.events.events == [EntryDeleted("top.txt", is_dir=False)]


class TestReplaceSafely:
    def test_file_onto_file_is_replaced_in_place(self, svc):
        deleted_first = []

        async def no_delete(path):
            deleted_first.append(path)
        svc.blobs.delete = no_delete

        run(svc.move("top.txt", "docs/a.txt", overwrite=True))
        assert deleted_first == []  # the rename replaces it; nothing deleted beforehand
        assert svc.index.entries["docs/a.txt"].size == 1
        assert svc.events.events == [
            EntryDeleted("docs/a.txt", is_dir=False),
            EntryMoved("top.txt", "docs/a.txt", is_dir=False),
        ]

    def test_failed_copy_keeps_the_old_file(self, svc):
        async def disk_full(source, dest):
            raise OSError(28, "No space left on device")
        svc.blobs.copy = disk_full

        with pytest.raises(OSError):
            run(svc.copy("top.txt", "docs/a.txt", overwrite=True))
        assert "docs/a.txt" in svc.blobs.files
        assert svc.index.entries["docs/a.txt"].size == 3

    def test_replace_folders_off_keeps_the_folder(self, svc):
        with pytest.raises(IsAFolder):
            run(svc.copy("top.txt", "docs", overwrite=True, replace_folders=False))
        assert "docs/a.txt" in svc.blobs.files and "docs/a.txt" in svc.index.entries

    def test_same_file_under_another_name_is_never_deleted(self, svc):
        async def same(a, b):
            return {a, b} == {"top.txt", "TOP.txt"}
        svc.blobs.same = same
        svc.blobs.add_file("TOP.txt", content=b"t")  # what a case-insensitive disk reports

        async def must_not_delete(path):
            raise AssertionError(f"deleted {path}")
        svc.blobs.delete = must_not_delete

        run(svc.move("top.txt", "TOP.txt", overwrite=True))
        run(svc.copy("TOP.txt", "top.txt", overwrite=True))
