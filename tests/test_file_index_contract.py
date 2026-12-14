"""
The FileIndex contract, checked against every adapter: the in-memory one and
the SQLite one (a real database file). A listing must include the folders that
only deeper paths imply (commit 579d081: S3 uploads create no folder rows).
"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import pythowncloud.db as db
from pythowncloud.config import settings
from pythowncloud.domain.entities import Folder, StoredFile
from pythowncloud.infrastructure.repositories.memory import InMemoryFileIndex
from pythowncloud.infrastructure.repositories.sqlite_index import SqliteFileIndex

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)

ENTRIES = [
    Folder(path="docs", name="docs", modified_at=T0),
    StoredFile(path="docs/a.txt", name="a.txt", size=3, modified_at=T0,
               checksum="c" * 64, md5="m" * 32, extension="txt"),
    StoredFile(path="b.txt", name="b.txt", size=5, modified_at=T0, extension="txt"),
    StoredFile(path="a/b/c.txt", name="c.txt", size=1, modified_at=T0 + timedelta(hours=2)),
    StoredFile(path="a_b/x.txt", name="x.txt", size=1, modified_at=T0),  # _ is a LIKE wildcard
]


async def _sqlite_index(tmp_path):
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "db_path_dir", str(tmp_path))
        await db.create_pool()
    await db.init_schema()
    for e in ENTRIES:
        await db.upsert_file(
            path=e.path, filename=e.name,
            extension=None if e.is_dir else e.extension,
            size=0 if e.is_dir else e.size,
            checksum="" if e.is_dir else e.checksum,
            is_dir=e.is_dir, modified_at=e.modified_at,
            md5="" if e.is_dir else e.md5,
        )
    return SqliteFileIndex()


async def _memory_index(tmp_path):
    return InMemoryFileIndex(ENTRIES)


@pytest.fixture(params=["memory", "sqlite"])
def check(request, tmp_path):
    """Run an async check against a fresh index of the given kind."""
    make = {"memory": _memory_index, "sqlite": _sqlite_index}[request.param]

    def run(fn):
        async def go():
            index = await make(tmp_path)
            try:
                return await fn(index)
            finally:
                await db.close_pool()
        return asyncio.run(go())
    return run


def _paths(entries):
    return [e.path for e in entries]


def test_available(check):
    assert check(lambda index: _async(index.available)) is True


def test_root_children_include_implied_folders(check):
    listing = check(lambda index: index.list_children(""))
    assert _paths(listing.folders) == ["a", "a_b", "docs"]
    assert _paths(listing.files) == ["b.txt"]
    implied = listing.folders[0]
    assert implied == Folder(path="a", name="a", modified_at=T0 + timedelta(hours=2))


def test_nested_implied_folder(check):
    assert _paths(check(lambda index: index.list_children("a"))) == ["a/b"]
    assert _paths(check(lambda index: index.list_children("a/b"))) == ["a/b/c.txt"]


def test_underscore_is_not_a_wildcard(check):
    assert _paths(check(lambda index: index.list_children("a_b"))) == ["a_b/x.txt"]


def test_get(check):
    entry = check(lambda index: index.get("docs/a.txt"))
    assert entry == ENTRIES[1]
    assert check(lambda index: index.get("docs")) == ENTRIES[0]
    assert check(lambda index: index.get("missing")) is None


def test_list_files_under(check):
    assert _paths(check(lambda index: index.list_files_under(""))) == [
        "a/b/c.txt", "a_b/x.txt", "b.txt", "docs/a.txt",
    ]
    assert _paths(check(lambda index: index.list_files_under("a"))) == ["a/b/c.txt"]
    assert _paths(check(lambda index: index.list_files_under("", after_key="a_b/x.txt", limit=1))) == [
        "b.txt",
    ]


async def _async(value):
    return value
