"""Ports: what the application needs from the outside world.

Adapters in ``pythowncloud.infrastructure.repositories`` implement them.
All paths are storage-relative, normalized, without a leading or trailing
slash, and ``""`` is the storage root.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import AsyncContextManager, Callable, Collection, Iterator, Protocol

from pythowncloud.domain.entities import Entry, FolderListing, IndexRecord, StoredFile
from pythowncloud.domain.events import Event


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

    async def search(
        self,
        q: str | None = None,
        extension: str | None = None,
        modified_after: datetime | None = None,
        modified_before: datetime | None = None,
        limit: int = 100,
    ) -> list[IndexRecord]:
        """Files and folders matching every filter given, newest first.

        q is part of the name (case is ignored; the SQLite adapter also reads
        ``%`` and ``_`` in it as wildcards), extension may carry a dot.
        """
        ...

    async def paths(self) -> list[str]:
        """The path of every entry."""
        ...

    async def is_empty(self) -> bool:
        """Whether the index has no entries (a fresh database)."""
        ...

    # Writes. While the index is not available they do nothing.

    async def upsert(self, entry: Entry) -> None:
        """Add or replace the entry at entry.path. The root never gets an entry."""
        ...

    async def delete(self, path: str) -> None:
        """Remove the entry at path and every entry under it."""
        ...

    async def remove(self, paths: Collection[str]) -> int:
        """Remove exactly these entries (nothing under them), all at once.
        Returns how many there were."""
        ...

    async def move(self, source: str, dest: str) -> None:
        """Re-key the entry at source and every entry under it to dest."""
        ...

    async def copy(self, source: str, dest: str) -> None:
        """Copy every entry under source (not source itself) to the same place under dest."""
        ...


class SessionStore(Protocol):
    """Login sessions: token -> expiry."""

    @property
    def available(self) -> bool:
        """False while the store cannot be reached. Checks then fail."""
        ...

    async def create(self, token: str, expires_at: datetime) -> None:
        """Remember token until expires_at."""
        ...

    async def valid(self, token: str) -> bool:
        """Whether token exists and has not expired."""
        ...

    async def delete(self, token: str) -> None:
        """Forget token. No error when it does not exist."""
        ...

    async def purge_expired(self) -> int:
        """Remove every expired session. Returns how many there were."""
        ...


@dataclass(frozen=True, slots=True)
class BlobStat:
    """What the blob store knows about a path."""

    is_dir: bool
    size: int
    modified_at: datetime


class StagedFile(Protocol):
    """An upload being received, not yet visible in storage."""

    size: int

    @property
    def sha256(self) -> str | None:
        """None when it was opened without SHA256."""
        ...

    @property
    def md5(self) -> str: ...

    async def write(self, chunk: bytes) -> None: ...


class Staging(Protocol):
    """Where uploads are received before they are put in storage."""

    def open(self, *, sha256: bool = True) -> AsyncContextManager[StagedFile]:
        """A new staged file. Whatever was not stored is removed on exit."""
        ...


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

    def walk(self) -> Iterator[str]:
        """The path of every file and folder in storage, a folder before its contents.

        Hidden ones are skipped without being entered. A link to a folder is
        listed but not entered; a link that is dangling or leads outside storage
        is left out. Raises OSError when storage itself cannot be listed.
        """
        ...

    # Changes. Callers check existence and overwrite rules first.

    async def delete(self, path: str) -> None:
        """Remove a file, or a folder with everything in it."""
        ...

    async def make_folder(self, path: str, parents: bool) -> None:
        """Create a folder (no error if it already is one). Without parents,
        the parent must exist (FileNotFoundError otherwise)."""
        ...

    async def move(self, source: str, dest: str) -> None:
        """Rename source to dest; its parent folders are created. dest does not
        exist, or is a file the rename replaces in one step."""
        ...

    async def copy(self, source: str, dest: str) -> None:
        """Copy a file (keeping its modification time) or a folder tree to dest;
        its parent folders are created. dest does not exist, or is a file the
        copy replaces in one step (the old file stays if the copy fails)."""
        ...

    async def remove_folder_if_empty(
        self, path: str, disposable: Callable[[str], bool]
    ) -> list[str] | None:
        """Remove the folder at path if it holds nothing but files whose names
        are disposable (they are deleted with it); never anything recursive.

        Returns the names of those files when path is gone afterwards (removed,
        or already missing), None when it is kept: it holds other entries
        (an upload that arrives first wins), is not a folder, is or lies under
        a link, or the removal failed.
        """
        ...

    async def same(self, a: str, b: str) -> bool:
        """Whether two existing paths are the same file or folder (symlinks,
        case-insensitive disks)."""
        ...

    async def hash(self, path: str) -> tuple[str, str]:
        """SHA256 and MD5 hex digests of a file's contents."""
        ...

    async def set_modified(self, path: str, modified_at: datetime) -> None: ...

    async def put(self, staged: StagedFile, path: str) -> None:
        """Make a staged upload the file at path, creating parent folders. An
        existing file is replaced in one step: it stays if this fails."""
        ...

    def canonical(self, path: str) -> str:
        """The path a write to path really goes to (symlinks followed)."""
        ...


@dataclass(frozen=True, slots=True)
class UploadedPart:
    """A part recorded for a multipart upload."""

    size: int
    md5: str


class MultipartStore(Protocol):
    """Multipart uploads in progress: their parts, until they are completed or aborted."""

    async def create(self, key: str) -> str:
        """Start an upload for key and return its id."""
        ...

    async def parts(self, upload_id: str) -> dict[int, UploadedPart] | None:
        """The recorded parts by number, or None when there is no such upload."""
        ...

    async def save_part(self, upload_id: str, number: int, staged: StagedFile) -> None:
        """Keep a staged file as part number, replacing an earlier one.
        Raises NoSuchUpload."""
        ...

    async def part_size(self, upload_id: str, number: int) -> int | None:
        """The bytes really stored for a part, or None when they are gone."""
        ...

    def assemble(self, upload_id: str, numbers: list[int]) -> AsyncContextManager[StagedFile]:
        """A staged file holding these parts, in this order."""
        ...

    async def discard(self, upload_id: str) -> None:
        """Forget the upload and its parts. No error when it does not exist."""
        ...


class ThumbnailResult(Enum):
    """What came of making a thumbnail."""

    MADE = "made"
    NONE = "none"  # nothing to show: audio without cover art, a type with no preview
    FAILED = "failed"


class Thumbnails(Protocol):
    """The preview images of files."""

    def wanted(self, path: str, size: int) -> bool:
        """Whether the file at path can have a thumbnail and has none yet."""
        ...

    async def generate(self, path: str) -> ThumbnailResult:
        """Make the thumbnail of the file at path.

        NONE when the file has no picture to show, which is not a failure.
        """
        ...

    async def paths(self) -> list[str]:
        """The paths of the files that have a thumbnail."""
        ...

    def remove(self, path: str) -> None: ...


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


class EventPublisher(Protocol):
    """Hands domain events to whoever subscribed to them."""

    async def publish(self, event: Event) -> None: ...
