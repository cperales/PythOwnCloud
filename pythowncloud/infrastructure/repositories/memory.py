"""In-memory adapters, for tests and for using the library without a disk or database."""
from __future__ import annotations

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


class InMemoryBlobStore:
    """A BlobStore that only records which files and folders exist."""

    root_name = "root"

    def __init__(self) -> None:
        self.files: dict[str, BlobStat] = {}
        self.folders: dict[str, BlobStat] = {}

    def add_file(self, path: str, size: int = 0, modified_at: datetime | None = None) -> None:
        self.files[path] = BlobStat(is_dir=False, size=size, modified_at=modified_at or _now())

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
