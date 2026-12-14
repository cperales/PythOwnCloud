"""ListingCache adapter: listings kept for a few seconds in a cachetools TTLCache."""
from __future__ import annotations

import posixpath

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
