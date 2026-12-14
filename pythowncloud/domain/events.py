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


Event = FolderCreated | EntryDeleted | EntryMoved | EntryCopied
