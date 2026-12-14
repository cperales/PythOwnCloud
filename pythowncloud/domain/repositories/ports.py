"""Ports: what the application needs from the outside world.

Adapters in ``pythowncloud.infrastructure.repositories`` implement them.
All paths are storage-relative, normalized, without a leading or trailing
slash, and ``""`` is the storage root.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Iterator, Protocol

from pythowncloud.domain.entities import Entry, FolderListing, StoredFile


class FileIndex(Protocol):
    """The metadata index of everything in storage (the SQLite ``files`` table)."""

    @property
    def available(self) -> bool:
        """False while the index is not open. Queries then return nothing."""
        ...

    async def get(self, path: str) -> Entry | None:
        """The indexed file or folder at path, or None."""
        ...

    async def list_children(self, folder: str) -> FolderListing:
        """The direct children of folder.

        Contract: the folders include those implied by deeper paths. A file
        indexed at ``a/b/c.txt`` with no row for ``a`` or ``a/b`` still makes
        ``a`` a child of the root and ``b`` a child of ``a`` (S3 uploads create
        no folder rows). Every protocol relies on this, so it lives here.
        """
        ...

    async def list_files_under(
        self, prefix: str, after_key: str = "", limit: int = 0
    ) -> list[StoredFile]:
        """Files (not folders) anywhere under prefix, sorted by path.

        Only paths greater than after_key are returned. When limit > 0, at
        most limit rows come back.
        """
        ...


@dataclass(frozen=True, slots=True)
class BlobStat:
    """What the blob store knows about a path."""

    is_dir: bool
    size: int
    modified_at: datetime


class BlobStore(Protocol):
    """Where file contents live (the local disk)."""

    @property
    def root_name(self) -> str:
        """A display name for the storage root."""
        ...

    async def stat(self, path: str) -> BlobStat | None:
        """Metadata for path, or None when nothing is there."""
        ...

    def iter_dir(self, path: str) -> Iterator[tuple[str, BlobStat]]:
        """Names and metadata of the direct children of a folder, hidden ones excluded."""
        ...


class ListingCache(Protocol):
    """A short-lived cache of folder listings, keyed by folder path."""

    def get(self, folder: str) -> FolderListing | None: ...

    def generation(self) -> int:
        """A counter that every invalidate() and clear() moves on."""
        ...

    def put(self, folder: str, listing: FolderListing, generation: int) -> None:
        """Cache listing, unless the cache was invalidated since generation was read
        (the listing may then predate a change)."""
        ...

    def invalidate(self, path: str) -> None:
        """Forget every listing a change at path can affect: the listings of
        all its ancestors, its own, and those of everything under it."""
        ...

    def clear(self) -> None: ...
