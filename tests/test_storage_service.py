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


class TestPruneEmptyParents:
    """S3 deletes (issue #47): folders left empty go, walking up to the first one still used."""

    def _tree(self, svc, *files):
        for path in files:
            svc.blobs.add_file(path, modified_at=T0, content=b"x")
            svc.index.put(StoredFile(path=path, name=path.rsplit("/", 1)[-1], size=1, modified_at=T0))
            folder = path.rsplit("/", 1)[0] if "/" in path else ""
            while folder:
                svc.blobs.add_folder(folder, modified_at=T0)
                svc.index.put(Folder(path=folder, name=folder.rsplit("/", 1)[-1], modified_at=T0))
                folder = folder.rsplit("/", 1)[0] if "/" in folder else ""

    def test_last_file_removes_every_empty_parent(self, svc):
        self._tree(svc, "a/b/c/f.txt")
        run(svc.delete("a/b/c/f.txt"))
        svc.events.events.clear()

        run(svc.prune_empty_parents(["a/b/c/f.txt"]))

        assert not any(p.startswith("a") for p in (*svc.blobs.files, *svc.blobs.folders))
        assert not any(p.startswith("a") for p in svc.index.entries)
        assert svc.events.events == [
            EntryDeleted("a/b/c", is_dir=True),
            EntryDeleted("a/b", is_dir=True),
            EntryDeleted("a", is_dir=True),
        ]

    def test_stops_at_the_first_folder_still_used(self, svc):
        self._tree(svc, "a/b/c/f.txt", "a/sibling.txt")
        run(svc.delete("a/b/c/f.txt"))

        run(svc.prune_empty_parents(["a/b/c/f.txt"]))

        assert "a" in svc.blobs.folders and "a" in svc.index.entries
        assert "a/b" not in svc.blobs.folders and "a/b" not in svc.index.entries
        assert "a/sibling.txt" in svc.blobs.files

    def test_many_paths_check_each_folder_once(self, svc):
        self._tree(svc, "m/x/1.txt", "m/x/2.txt", "m/y/3.txt", "m/keep.txt")
        for path in ("m/x/1.txt", "m/x/2.txt", "m/y/3.txt"):
            run(svc.delete(path))
        calls = []
        remove = svc.blobs.remove_folder_if_empty

        async def counting(path, disposable):
            calls.append(path)
            return await remove(path, disposable)

        svc.blobs.remove_folder_if_empty = counting
        run(svc.prune_empty_parents(["m/x/1.txt", "m/x/2.txt", "m/y/3.txt"]))

        assert sorted(calls) == ["m", "m/x", "m/y"]
        assert "m" in svc.blobs.folders and "m/x" not in svc.blobs.folders

    def test_kept_folder_keeps_every_folder_above(self, svc):
        self._tree(svc, "k/full/other.txt", "k/full/deep/f.txt")
        run(svc.delete("k/full/deep/f.txt"))
        calls = []
        remove = svc.blobs.remove_folder_if_empty

        async def counting(path, disposable):
            calls.append(path)
            return await remove(path, disposable)

        svc.blobs.remove_folder_if_empty = counting
        run(svc.prune_empty_parents(["k/full/deep/f.txt"]))

        assert calls == ["k/full/deep", "k/full"]
        assert "k" in svc.blobs.folders

    def test_root_is_never_removed(self, svc):
        run(svc.delete("top.txt"))
        run(svc.prune_empty_parents(["top.txt", "", ".", "x/../.."]))
        assert svc.events.events == [EntryDeleted("top.txt", is_dir=False)]

    def test_os_artefacts_do_not_keep_a_folder(self, svc):
        self._tree(svc, "j/f.txt", "j/.DS_Store", "j/Thumbs.db", "j/._f.txt")
        run(svc.delete("j/f.txt"))

        run(svc.prune_empty_parents(["j/f.txt"]))

        assert not any(p.startswith("j") for p in (*svc.blobs.files, *svc.blobs.folders))
        assert not any(p.startswith("j") for p in svc.index.entries)

    def test_other_hidden_entries_keep_a_folder(self, svc):
        self._tree(svc, "h/f.txt", "h/.poc-staging-abc")
        run(svc.delete("h/f.txt"))

        run(svc.prune_empty_parents(["h/f.txt"]))

        assert "h" in svc.blobs.folders and "h/.poc-staging-abc" in svc.blobs.files

    def test_plain_delete_keeps_the_folder(self, svc):
        self._tree(svc, "p/q/f.txt")
        run(svc.delete("p/q/f.txt"))
        assert "p/q" in svc.blobs.folders and "p/q" in svc.index.entries

    def test_blob_store_failure_is_logged_not_raised(self, svc, caplog):
        self._tree(svc, "e/f/g.txt")
        run(svc.delete("e/f/g.txt"))

        async def broken(path, disposable):
            raise PermissionError(path)

        svc.blobs.remove_folder_if_empty = broken
        with caplog.at_level(logging.WARNING):
            run(svc.prune_empty_parents(["e/f/g.txt"]))

        assert "Could not prune empty folder e/f" in caplog.text
        assert "e/f" in svc.index.entries and "e" in svc.index.entries

    def test_index_failure_is_logged_and_folder_still_goes(self, svc, caplog):
        self._tree(svc, "i/f.txt")
        run(svc.delete("i/f.txt"))

        async def broken(paths):
            raise RuntimeError("db down")

        svc.index.remove = broken
        with caplog.at_level(logging.WARNING):
            run(svc.prune_empty_parents(["i/f.txt"]))

        assert "i" not in svc.blobs.folders
        assert "Index removal of i failed" in caplog.text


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
