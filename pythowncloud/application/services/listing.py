"""Use case: look at what a folder holds. Every protocol lists through here."""
from __future__ import annotations

import posixpath

from pythowncloud.application.validators import normalize_path
from pythowncloud.domain.entities import Entry, Folder, FolderListing, StoredFile
from pythowncloud.domain.exceptions import NotAFolder, NotFound
from pythowncloud.domain.repositories import BlobStore, FileIndex, ListingCache


class ListingService:
    def __init__(self, index: FileIndex, blobs: BlobStore, cache: ListingCache) -> None:
        self.index = index
        self.blobs = blobs
        self.cache = cache

    async def list_folder(self, path: str, *, must_exist: bool = True) -> FolderListing:
        """The direct children of a folder, folders first.

        With must_exist, raises NotFound when nothing is at path and NotAFolder
        when a file is. Without it (S3 prefixes), a missing folder lists empty.
        Raises InvalidPath for a path outside storage.
        """
        folder = normalize_path(path)
        if must_exist:
            stat = await self.blobs.stat(folder)
            if stat is None:
                raise NotFound(folder)
            if not stat.is_dir:
                raise NotAFolder(folder)

        cached = self.cache.get(folder)
        if cached is not None:
            return cached
        generation = self.cache.generation()
        listing = await self.index.list_children(folder)
        # An index that is not open answers empty: caching that would hide
        # the real contents once it opens.
        if self.index.available:
            self.cache.put(folder, listing, generation)
        return listing

    async def get_entry(self, path: str) -> Entry:
        """The file or folder at path: its index entry, else what the blob store reports.

        Raises NotFound when neither knows it.
        """
        rel = normalize_path(path)
        stat = await self.blobs.stat(rel)
        if stat is None:
            raise NotFound(rel)
        if rel == "":
            return Folder(path="", name=self.blobs.root_name, modified_at=stat.modified_at)

        entry = await self.index.get(rel)
        if entry is not None and entry.is_dir == stat.is_dir:
            return entry
        name = posixpath.basename(rel)
        if stat.is_dir:
            return Folder(path=rel, name=name, modified_at=stat.modified_at)
        return StoredFile(path=rel, name=name, size=stat.size, modified_at=stat.modified_at)

    async def list_files_under(
        self, prefix: str, after_key: str = "", limit: int = 0
    ) -> list[StoredFile]:
        """Files anywhere under prefix, sorted by path (S3 flat listing)."""
        return await self.index.list_files_under(normalize_path(prefix), after_key, limit)

    def invalidate(self, path: str) -> None:
        """Forget cached listings that a change at path affects."""
        self.cache.invalidate(path)
