"""ListingCache adapter: listings kept for a few seconds in a cachetools TTLCache."""
from __future__ import annotations

import os
import posixpath
from pathlib import Path

from cachetools import TTLCache

from pythowncloud.domain.entities import FolderListing


def _key(path: str) -> str:
    """One key format: the folder path without slashes at the ends, "" for the root."""
    key = path.strip("/")
    return "" if key == "." else key


class TTLListingCache:
    def __init__(self, maxsize: int = 256, ttl: float = 30) -> None:
        self._cache: TTLCache[str, FolderListing] = TTLCache(maxsize=maxsize, ttl=ttl)
        self._generation = 0

    def get(self, folder: str) -> FolderListing | None:
        return self._cache.get(_key(folder))

    def generation(self) -> int:
        return self._generation

    def put(self, folder: str, listing: FolderListing, generation: int) -> None:
        # Read before a change that was invalidated meanwhile: may be stale, skip it
        if generation == self._generation:
            self._cache[_key(folder)] = listing

    def invalidate(self, path: str) -> None:
        self._generation += 1
        path = _key(path)
        if path == "":
            self._cache.clear()
            return
        # Every ancestor: a new deep path adds implied folders all the way up.
        ancestor = path
        while ancestor:
            self._cache.pop(ancestor, None)
            ancestor = posixpath.dirname(ancestor)
        self._cache.pop("", None)
        # Everything under it: a deleted or moved folder takes its subfolders along.
        inside = path + "/"
        for key in [k for k in self._cache if k.startswith(inside)]:
            self._cache.pop(key, None)

    def clear(self) -> None:
        self._generation += 1
        self._cache.clear()

    def __len__(self) -> int:
        return len(self._cache)


class SharedTTLListingCache(TTLListingCache):
    """A TTLListingCache per worker that every worker's change clears.

    A change anywhere writes a fresh random token to ``listing-cache.token``.
    Before each use a worker compares it with the last one it saw; if it
    differs, it drops its whole cache and bumps its generation, so a listing
    read before that change is not stored either. Coarser than the selective
    invalidation, but correct across processes.
    """

    def __init__(self, lock_dir: Path, maxsize: int = 256, ttl: float = 30) -> None:
        super().__init__(maxsize=maxsize, ttl=ttl)
        self._token_file = lock_dir / "listing-cache.token"
        self._fd: int | None = None
        self._seen = b""

    def _file(self) -> int:
        if self._fd is None:
            self._token_file.parent.mkdir(parents=True, exist_ok=True)
            self._fd = os.open(self._token_file, os.O_RDWR | os.O_CREAT, 0o600)
        return self._fd

    def _sync(self) -> None:
        token = os.pread(self._file(), 8, 0)
        if token != self._seen:
            self._seen = token
            self._generation += 1
            self._cache.clear()

    def _announce(self) -> None:
        token = os.urandom(8)
        os.pwrite(self._file(), token, 0)
        self._seen = token

    def get(self, folder: str) -> FolderListing | None:
        self._sync()
        return super().get(folder)

    def generation(self) -> int:
        self._sync()
        return self._generation

    def put(self, folder: str, listing: FolderListing, generation: int) -> None:
        self._sync()
        super().put(folder, listing, generation)

    def invalidate(self, path: str) -> None:
        self._sync()
        super().invalidate(path)
        self._announce()

    def clear(self) -> None:
        self._sync()
        super().clear()
        self._announce()
