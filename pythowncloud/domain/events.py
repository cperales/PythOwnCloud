"""Events the storage use cases publish after a change is on disk and in the index.

Subscribers (the listing cache, thumbnails) react to them, so the use cases
don't need to know they exist. Paths are normalized and storage-relative.
"""
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class FolderCreated:
    path: str


@dataclass(frozen=True, slots=True)
class EntryDeleted:
    path: str
    is_dir: bool


@dataclass(frozen=True, slots=True)
class EntryMoved:
    source: str
    dest: str
    is_dir: bool


@dataclass(frozen=True, slots=True)
class EntryCopied:
    source: str
    dest: str
    is_dir: bool


@dataclass(frozen=True, slots=True)
class FileStored:
    """An upload created or replaced the file at path."""

    path: str


@dataclass(frozen=True, slots=True)
class IndexReconciled:
    """A scan brought the index in line with storage: anything may have changed."""


Event = FolderCreated | EntryDeleted | EntryMoved | EntryCopied | FileStored | IndexReconciled
