"""Entities for what storage holds: files, folders and folder listings."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Iterator


@dataclass(frozen=True, slots=True)
class StoredFile:
    """A file. ``path`` is relative to the storage root, without a leading slash."""

    path: str
    name: str
    size: int
    modified_at: datetime
    checksum: str = ""  # SHA256 hex, "" when unknown
    md5: str = ""       # MD5 hex (S3 ETag), "" when unknown
    extension: str | None = None  # lower case, without the dot

    def describes(self, size: int, modified_at: datetime) -> bool:
        """Whether this entry, and so its checksums, is of a file with this size and time."""
        return self.size == size and self.modified_at == modified_at

    @property
    def is_dir(self) -> bool:
        return False


@dataclass(frozen=True, slots=True)
class Folder:
    """A folder. The storage root is ``Folder(path="", ...)``."""

    path: str
    name: str
    modified_at: datetime

    @property
    def is_dir(self) -> bool:
        return True


Entry = StoredFile | Folder


@dataclass(frozen=True, slots=True)
class IndexRecord:
    """An index entry with everything stored about it, as a search returns it.

    The fields keep their stored form (timestamps as text, ``is_dir`` as 0 or
    1): the search API sends them as they are.
    """

    id: int | None
    path: str
    filename: str
    extension: str | None
    size: int
    checksum: str
    is_dir: int
    author: str
    created_at: str
    modified_at: str
    scanned_at: str
    md5: str


@dataclass(frozen=True, slots=True)
class FolderListing:
    """The direct children of a folder: folders and files, each sorted by name."""

    path: str
    folders: tuple[Folder, ...] = ()
    files: tuple[StoredFile, ...] = ()

    def __iter__(self) -> Iterator[Entry]:
        """Folders first, then files."""
        yield from self.folders
        yield from self.files

    def __len__(self) -> int:
        return len(self.folders) + len(self.files)
