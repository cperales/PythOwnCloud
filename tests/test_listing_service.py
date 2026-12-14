"""
ListingService against the in-memory adapters: no HTTP, no disk, no database.
"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from pythowncloud.application.services import ListingService
from pythowncloud.domain.entities import Folder, StoredFile
from pythowncloud.domain.exceptions import InvalidPath, NotAFolder, NotFound
from pythowncloud.infrastructure.repositories.memory import InMemoryBlobStore, InMemoryFileIndex
from pythowncloud.infrastructure.repositories.ttl_cache import TTLListingCache

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _file(path, size=1, at=T0):
    return StoredFile(path=path, name=path.rsplit("/", 1)[-1], size=size, modified_at=at)


def _folder(path, at=T0):
    return Folder(path=path, name=path.rsplit("/", 1)[-1], modified_at=at)


@pytest.fixture
def service():
    index = InMemoryFileIndex([
        _folder("docs"),
        _file("docs/a.txt"),
        _file("b.txt"),
        _file("s3/deep/key.bin", at=T0 + timedelta(days=1)),  # no folder rows: S3 upload
    ])
    blobs = InMemoryBlobStore()
    for entry in index.entries.values():
        (blobs.add_folder if entry.is_dir else blobs.add_file)(entry.path)
    return ListingService(index, blobs, TTLListingCache())


def run(coro):
    return asyncio.run(coro)


def _names(listing):
    return [e.name for e in listing]


class TestListFolder:
    def test_folders_first_then_files_by_name(self, service):
        assert _names(run(service.list_folder(""))) == ["docs", "s3", "b.txt"]

    def test_folders_implied_by_deeper_paths(self, service):
        root = run(service.list_folder(""))
        s3 = next(f for f in root.folders if f.name == "s3")
        assert s3.modified_at == T0 + timedelta(days=1)
        assert _names(run(service.list_folder("s3"))) == ["deep"]
        assert _names(run(service.list_folder("s3/deep"))) == ["key.bin"]

    @pytest.mark.parametrize("path", ["", "/", ".", "docs/..", "/docs/../"])
    def test_root_spellings(self, service, path):
        assert run(service.list_folder(path)).path == ""

    def test_missing_folder(self, service):
        with pytest.raises(NotFound):
            run(service.list_folder("nope"))

    def test_missing_folder_lists_empty_when_allowed(self, service):
        assert len(run(service.list_folder("nope", must_exist=False))) == 0

    def test_file_is_not_a_folder(self, service):
        with pytest.raises(NotAFolder):
            run(service.list_folder("b.txt"))

    @pytest.mark.parametrize("path", ["..", "../x", "a/../../x"])
    def test_traversal(self, service, path):
        with pytest.raises(InvalidPath):
            run(service.list_folder(path))

    def test_cached_until_invalidated(self, service):
        assert _names(run(service.list_folder("docs"))) == ["a.txt"]
        service.index.put(_file("docs/new.txt"))
        assert _names(run(service.list_folder("docs"))) == ["a.txt"]
        service.invalidate("docs/new.txt")
        assert _names(run(service.list_folder("docs"))) == ["a.txt", "new.txt"]

    def test_unavailable_index_is_not_cached(self, service):
        service.index.available = False
        assert len(run(service.list_folder("docs"))) == 0
        service.index.available = True
        assert _names(run(service.list_folder("docs"))) == ["a.txt"]


class TestGetEntry:
    def test_indexed_file(self, service):
        entry = run(service.get_entry("docs/a.txt"))
        assert entry == _file("docs/a.txt")

    def test_root(self, service):
        entry = run(service.get_entry("/"))
        assert entry.is_dir and entry.path == "" and entry.name == "root"

    def test_falls_back_to_blob_store(self, service):
        service.blobs.add_file("unindexed.bin", size=7)
        entry = run(service.get_entry("unindexed.bin"))
        assert isinstance(entry, StoredFile)
        assert (entry.name, entry.size, entry.checksum) == ("unindexed.bin", 7, "")

    def test_implied_folder_without_row(self, service):
        entry = run(service.get_entry("s3/deep"))
        assert isinstance(entry, Folder) and entry.name == "deep"

    def test_missing(self, service):
        with pytest.raises(NotFound):
            run(service.get_entry("nope"))


def test_list_files_under(service):
    files = run(service.list_files_under("", after_key="b.txt", limit=1))
    assert [f.path for f in files] == ["docs/a.txt"]
    assert [f.path for f in run(service.list_files_under("/s3/"))] == ["s3/deep/key.bin"]


def test_change_during_query_is_not_cached(service):
    """An upload that lands while list_folder awaits the index must not be hidden by the cache."""
    original = service.index.list_children

    async def slow_list(folder):
        listing = await original(folder)
        service.index.put(_file("docs/late.txt"))
        service.invalidate("docs/late.txt")
        return listing

    service.index.list_children = slow_list
    assert _names(run(service.list_folder("docs"))) == ["a.txt"]
    service.index.list_children = original
    assert _names(run(service.list_folder("docs"))) == ["a.txt", "late.txt"]


def test_unreadable_path_is_not_found(tmp_path):
    from pythowncloud.infrastructure.repositories.local_disk import LocalDiskBlobStore

    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    blobs = LocalDiskBlobStore(lambda: tmp_path)
    svc = ListingService(InMemoryFileIndex(), blobs, TTLListingCache())
    for path in ("loop", "x" * 300):
        with pytest.raises(NotFound):
            run(svc.list_folder(path))
