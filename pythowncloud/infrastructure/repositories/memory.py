"""In-memory adapters, for tests and for using the library without a disk or database."""
from __future__ import annotations

import dataclasses
import hashlib
import posixpath
from datetime import datetime, timezone
from typing import Iterator

from pythowncloud.domain.entities import Entry, Folder, FolderListing, StoredFile
from pythowncloud.domain.repositories import BlobStat


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _under(path: str, folder: str) -> str | None:
    """path relative to folder, or None when it is not inside it."""
    if folder == "":
        return path or None
    if path.startswith(folder + "/"):
        return path[len(folder) + 1:]
    return None


class InMemoryFileIndex:
    """A FileIndex in a dict, keyed by path."""

    def __init__(self, entries: list[Entry] = ()) -> None:
        self.entries: dict[str, Entry] = {e.path: e for e in entries}
        self.available = True

    def put(self, entry: Entry) -> None:
        self.entries[entry.path] = entry

    def remove(self, path: str) -> None:
        self.entries.pop(path, None)

    async def get(self, path: str) -> Entry | None:
        return self.entries.get(path) if self.available else None

    async def list_children(self, folder: str) -> FolderListing:
        if not self.available:
            return FolderListing(path=folder)
        folders: dict[str, Folder] = {}
        files: list[StoredFile] = []
        implied: dict[str, datetime] = {}
        for path, entry in self.entries.items():
            rest = _under(path, folder)
            if rest is None:
                continue
            if "/" not in rest:
                if entry.is_dir:
                    folders[path] = entry
                else:
                    files.append(entry)
            else:
                # A deeper path implies a folder, dated by its newest entry.
                child = posixpath.join(folder, rest.split("/", 1)[0])
                if child not in implied or entry.modified_at > implied[child]:
                    implied[child] = entry.modified_at
        for child, modified_at in implied.items():
            folders.setdefault(
                child, Folder(path=child, name=posixpath.basename(child), modified_at=modified_at)
            )
        return FolderListing(
            path=folder,
            folders=tuple(sorted(folders.values(), key=lambda f: f.name)),
            files=tuple(sorted(files, key=lambda f: f.name)),
        )

    async def list_files_under(
        self, prefix: str, after_key: str = "", limit: int = 0
    ) -> list[StoredFile]:
        if not self.available:
            return []
        found = sorted(
            (e for e in self.entries.values()
             if not e.is_dir and _under(e.path, prefix) is not None and e.path > after_key),
            key=lambda e: e.path,
        )
        return found[:limit] if limit > 0 else found

    def _tree(self, path: str) -> list[str]:
        return [p for p in self.entries if p == path or _under(p, path) is not None]

    async def upsert(self, entry: Entry) -> None:
        if self.available and entry.path:
            self.entries[entry.path] = entry

    async def delete(self, path: str) -> None:
        if self.available:
            for p in self._tree(path):
                del self.entries[p]

    async def move(self, source: str, dest: str) -> None:
        if not self.available:
            return
        for p in self._tree(source):
            new = dest + p[len(source):]
            self.entries[new] = dataclasses.replace(
                self.entries.pop(p), path=new, name=posixpath.basename(new)
            )

    async def copy(self, source: str, dest: str) -> None:
        if not self.available:
            return
        for p in [p for p in self._tree(source) if p != source]:
            new = dest + p[len(source):]
            self.entries[new] = dataclasses.replace(self.entries[p], path=new)


class InMemoryBlobStore:
    """A BlobStore that only records which files and folders exist."""

    root_name = "root"

    def __init__(self) -> None:
        self.files: dict[str, BlobStat] = {}
        self.folders: dict[str, BlobStat] = {}
        self.contents: dict[str, bytes] = {}

    def add_file(
        self, path: str, size: int = 0, modified_at: datetime | None = None, content: bytes = b""
    ) -> None:
        self.files[path] = BlobStat(
            is_dir=False, size=size or len(content), modified_at=modified_at or _now()
        )
        self.contents[path] = content

    def add_folder(self, path: str, modified_at: datetime | None = None) -> None:
        self.folders[path] = BlobStat(is_dir=True, size=0, modified_at=modified_at or _now())

    async def stat(self, path: str) -> BlobStat | None:
        if path in self.files:
            return self.files[path]
        if path in self.folders:
            return self.folders[path]
        if path == "" or any(_under(p, path) for p in (*self.files, *self.folders)):
            return BlobStat(is_dir=True, size=0, modified_at=_now())
        return None

    def iter_dir(self, path: str) -> Iterator[tuple[str, BlobStat]]:
        children: dict[str, BlobStat] = {}
        for p, stat in (*self.folders.items(), *self.files.items()):
            rest = _under(p, path)
            if rest is None:
                continue
            name = rest.split("/", 1)[0]
            if name.startswith("."):
                continue
            if "/" in rest:
                children.setdefault(name, BlobStat(is_dir=True, size=0, modified_at=stat.modified_at))
            else:
                children[name] = stat
        yield from sorted(children.items())

    def _tree(self, path: str) -> list[tuple[dict, str]]:
        return [
            (store, p)
            for store in (self.files, self.folders, self.contents)
            for p in list(store)
            if p == path or _under(p, path) is not None
        ]

    async def delete(self, path: str) -> None:
        for store, p in self._tree(path):
            del store[p]

    async def make_folder(self, path: str, parents: bool) -> None:
        parent = posixpath.dirname(path)
        parent_stat = await self.stat(parent)
        if parent_stat is not None and not parent_stat.is_dir:
            raise NotADirectoryError(parent)
        if not parents and parent_stat is None:
            raise FileNotFoundError(parent)
        self.add_folder(path)

    async def move(self, source: str, dest: str) -> None:
        for store, p in self._tree(source):
            store[dest + p[len(source):]] = store.pop(p)

    async def copy(self, source: str, dest: str) -> None:
        for store, p in self._tree(source):
            store[dest + p[len(source):]] = store[p]

    async def same(self, a: str, b: str) -> bool:
        return a == b

    async def hash(self, path: str) -> tuple[str, str]:
        content = self.contents.get(path, b"")
        return hashlib.sha256(content).hexdigest(), hashlib.md5(content).hexdigest()

    async def set_modified(self, path: str, modified_at: datetime) -> None:
        store = self.files if path in self.files else self.folders
        store[path] = dataclasses.replace(store[path], modified_at=modified_at)
