"""Use cases that change the folder tree: delete, prune empty folders, make a
folder, move, copy.

Every protocol (REST, WebDAV, S3, the browser) calls these, so the storage
rules live here once. Each one runs in the same order: validate the paths,
change the blob store, write the index, publish events. The disk is the
truth: an index write that fails is logged and left for the next scan.
"""
from __future__ import annotations

import logging
import posixpath
from datetime import datetime
from typing import Awaitable, Iterable, Literal

from pythowncloud.application.validators import is_inside, normalize_path, parent_of
from pythowncloud.domain.entities import Entry, Folder, StoredFile
from pythowncloud.domain.events import EntryCopied, EntryDeleted, EntryMoved, FolderCreated
from pythowncloud.domain.exceptions import (
    AlreadyExists,
    InvalidPath,
    IsAFolder,
    NotAFolder,
    NotFound,
)
from pythowncloud.domain.repositories import BlobStat, BlobStore, EventPublisher, FileIndex

logger = logging.getLogger(__name__)

Kind = Literal["file", "folder"] | None

# Files operating systems leave in folders by themselves. A folder holding only
# these counts as empty when pruning, and they are deleted with it.
_DISPOSABLE_NAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})


def is_disposable(name: str) -> bool:
    """Whether name is an OS artefact (Finder, Explorer) that doesn't keep a folder."""
    return name.lower() in _DISPOSABLE_NAMES or name.startswith("._")


def _extension(path: str) -> str | None:
    return posixpath.splitext(path)[1].lstrip(".").lower() or None


def _entry_from_stat(path: str, stat: BlobStat, root_name: str = "") -> Entry:
    name = posixpath.basename(path) or root_name
    if stat.is_dir:
        return Folder(path=path, name=name, modified_at=stat.modified_at)
    return StoredFile(
        path=path, name=name, size=stat.size, modified_at=stat.modified_at,
        extension=_extension(path),
    )


def _check_kind(path: str, stat: BlobStat, only: Kind) -> None:
    if only == "file" and stat.is_dir:
        raise IsAFolder(path)
    if only == "folder" and not stat.is_dir:
        raise NotAFolder(path)


class StorageService:
    def __init__(self, index: FileIndex, blobs: BlobStore, events: EventPublisher) -> None:
        self.index = index
        self.blobs = blobs
        self.events = events

    async def _index_write(self, what: str, write: Awaitable[None]) -> None:
        try:
            await write
        except Exception:
            logger.warning("Index %s failed; the next scan repairs it", what, exc_info=True)

    async def _stat(self, path: str) -> BlobStat:
        stat = await self.blobs.stat(path)
        if stat is None:
            raise NotFound(path)
        return stat

    # ─── Delete ──────────────────────────────────────────────────────────────

    async def delete(self, path: str, *, only: Kind = None, missing_ok: bool = False) -> Entry | None:
        """Delete a file, or a folder with everything in it.

        only="file" refuses a folder (IsAFolder), only="folder" a file
        (NotAFolder). With missing_ok, a path with nothing on disk is not an
        error: its stale index entries are removed and None is returned.
        """
        rel = normalize_path(path, allow_root=False)
        stat = await self.blobs.stat(rel)
        if stat is None:
            if not missing_ok:
                raise NotFound(rel)
            await self._index_write(f"delete of {rel}", self.index.delete(rel))
            await self.events.publish(EntryDeleted(rel, is_dir=False))
            return None
        _check_kind(rel, stat, only)

        await self.blobs.delete(rel)
        await self._index_write(f"delete of {rel}", self.index.delete(rel))
        await self.events.publish(EntryDeleted(rel, is_dir=stat.is_dir))
        return _entry_from_stat(rel, stat)

    async def prune_empty_parents(self, paths: Iterable[str]) -> None:
        """Remove the folders above paths that are now empty, deepest first.

        For S3, where a folder exists only while some key is under it: called
        after its deletes, never by REST, WebDAV or the browser, which keep
        folders. A folder holding only disposable files (is_disposable) counts
        as empty; any other entry, hidden ones included, keeps it and every
        folder above it. The root is never removed. Never raises: the deletes
        it follows have already succeeded.
        """
        folders: set[str] = set()
        for path in paths:
            try:
                folder = parent_of(normalize_path(path, allow_root=False))
            except InvalidPath:  # RootNotAllowed included
                continue
            while folder and folder not in folders:
                folders.add(folder)
                folder = parent_of(folder)

        kept: set[str] = set()
        for folder in sorted(folders, key=lambda f: f.count("/"), reverse=True):
            if folder in kept:
                continue
            try:
                removed = await self.blobs.remove_folder_if_empty(folder, is_disposable)
            except Exception:
                logger.warning("Could not prune empty folder %s", folder, exc_info=True)
                removed = None
            if removed is None:
                while folder:
                    kept.add(folder)
                    folder = parent_of(folder)
                continue
            # Exact rows, not the subtree: an upload may already be refilling the folder
            rows = [folder, *(f"{folder}/{name}" for name in removed)]
            await self._index_write(f"removal of {folder}", self.index.remove(rows))
            await self.events.publish(EntryDeleted(folder, is_dir=True))

    # ─── Make a folder ───────────────────────────────────────────────────────

    async def make_folder(self, path: str, *, parents: bool = True) -> Folder:
        """Create a folder; an existing folder is fine.

        Raises AlreadyExists when a file is at path. Without parents, raises
        NotFound when the parent folder is missing; NotAFolder when a file is
        in the way of the parent.
        """
        rel = normalize_path(path)
        stat = await self.blobs.stat(rel)
        if stat is not None and not stat.is_dir:
            raise AlreadyExists(rel)
        if rel == "":
            # The root always exists and never gets an index entry
            return Folder(path="", name=self.blobs.root_name, modified_at=stat.modified_at)

        if stat is None:
            try:
                await self.blobs.make_folder(rel, parents)
            except FileNotFoundError:
                raise NotFound(parent_of(rel))
            except (NotADirectoryError, FileExistsError):
                raise NotAFolder(parent_of(rel))
            stat = await self._stat(rel)

        folder = Folder(path=rel, name=posixpath.basename(rel), modified_at=stat.modified_at)
        await self._index_write(f"upsert of {rel}", self.index.upsert(folder))
        await self.events.publish(FolderCreated(rel))
        return folder

    # ─── Move and copy ───────────────────────────────────────────────────────

    async def _prepare_destination(
        self, src: str, dst: str, src_is_dir: bool, overwrite: bool, replace_folders: bool = True
    ) -> bool:
        """Check that src can go to dst. Returns True when dst is a file that the
        move or copy replaces in one step; an existing folder at dst is deleted
        first (refused with IsAFolder when replace_folders is off)."""
        if src_is_dir and is_inside(dst, src):
            raise InvalidPath(dst, "Cannot put a folder inside itself")
        dst_stat = await self.blobs.stat(dst)
        if dst_stat is None:
            return False
        if not overwrite:
            raise AlreadyExists(dst)
        if is_inside(src, dst):
            # Replacing dst would delete src with it
            raise InvalidPath(dst, "Cannot replace a folder with something inside it")
        if not dst_stat.is_dir and not src_is_dir:
            # Replaced in place, so a failed copy leaves the old file
            return True
        if dst_stat.is_dir and not replace_folders:
            raise IsAFolder(dst)
        await self.delete(dst)
        return False

    async def _clear_index_at(self, dst: str, replaced_file: bool) -> None:
        """After the disk change: drop index entries at dst (a replaced file, or
        rows a change the index missed left behind) so they can't clash."""
        await self._index_write(f"cleanup of {dst}", self.index.delete(dst))
        if replaced_file:
            await self.events.publish(EntryDeleted(dst, is_dir=False))

    async def move(self, source: str, dest: str, *, overwrite: bool = False) -> Entry | None:
        """Move or rename a file or folder. Returns None when source and dest are the same.

        Raises NotFound for a missing source, AlreadyExists when dest exists and
        overwrite is off (with overwrite, dest is deleted first, folders too),
        and InvalidPath for a folder moved inside itself.
        """
        src = normalize_path(source, allow_root=False)
        dst = normalize_path(dest, allow_root=False)
        stat = await self._stat(src)
        if src == dst:
            return None
        if await self._is_same(src, dst):
            # The same file under another name (case-insensitive disk, symlink):
            # a rename, with nothing at dst to delete first
            replaced = False
        else:
            replaced = await self._prepare_destination(src, dst, stat.is_dir, overwrite)

        await self.blobs.move(src, dst)
        await self._clear_index_at(dst, replaced)
        await self._index_write(f"move of {src} to {dst}", self.index.move(src, dst))
        await self.events.publish(EntryMoved(src, dst, is_dir=stat.is_dir))
        return await self._entry(dst)

    async def copy(
        self,
        source: str,
        dest: str,
        *,
        overwrite: bool = False,
        only: Kind = None,
        modified_at: datetime | None = None,
        replace_folders: bool = True,
    ) -> Entry:
        """Copy a file or folder, with its index entries.

        A copied file keeps the source's checksums when the index has them for
        the same size and modification time; otherwise the copy is hashed.
        modified_at sets the copy's modification time. Copying a file onto
        itself only applies modified_at (an S3 metadata update).
        Errors as for move; only="file" refuses a folder source (IsAFolder),
        and replace_folders=False an existing folder at dest (IsAFolder).
        """
        src = normalize_path(source, allow_root=False)
        dst = normalize_path(dest, allow_root=False)
        stat = await self._stat(src)
        _check_kind(src, stat, only)

        if src != dst and await self._is_same(src, dst):
            dst = src  # the same file under another name: copying it onto itself
        if src == dst:
            if stat.is_dir:
                return await self._entry(dst)
        else:
            replaced = await self._prepare_destination(
                src, dst, stat.is_dir, overwrite, replace_folders
            )
            await self.blobs.copy(src, dst)
            await self._clear_index_at(dst, replaced)
        if modified_at is not None:
            await self.blobs.set_modified(dst, modified_at)
        dst_stat = await self._stat(dst)

        if stat.is_dir:
            await self._index_write(f"copy of {src} to {dst}", self.index.copy(src, dst))
            entry: Entry = Folder(path=dst, name=posixpath.basename(dst), modified_at=dst_stat.modified_at)
        else:
            checksum, md5 = await self._checksums(src, stat, dst)
            entry = StoredFile(
                path=dst, name=posixpath.basename(dst), size=dst_stat.size,
                modified_at=dst_stat.modified_at, checksum=checksum, md5=md5,
                extension=_extension(dst),
            )
        await self._index_write(f"upsert of {dst}", self.index.upsert(entry))
        await self.events.publish(EntryCopied(src, dst, is_dir=stat.is_dir))
        return entry

    async def _is_same(self, src: str, dst: str) -> bool:
        return await self.blobs.stat(dst) is not None and await self.blobs.same(src, dst)

    async def _checksums(self, src: str, src_stat: BlobStat, dst: str) -> tuple[str, str]:
        """The source's indexed checksums if they still describe its contents, else a fresh hash of dst."""
        known = await self.index.get(src)
        if (
            isinstance(known, StoredFile)
            and known.checksum and known.md5
            and known.describes(src_stat.size, src_stat.modified_at)
        ):
            return known.checksum, known.md5
        return await self.blobs.hash(dst)

    async def _entry(self, path: str) -> Entry:
        entry = await self.index.get(path)
        return entry if entry is not None else _entry_from_stat(path, await self._stat(path))
