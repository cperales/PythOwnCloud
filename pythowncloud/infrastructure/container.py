"""Wiring: which adapters the server uses. Hand-written, no DI framework."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from pythowncloud.application.services import ListingService
from pythowncloud.domain.repositories import BlobStore, FileIndex, ListingCache


@dataclass
class Container:
    index: FileIndex
    blobs: BlobStore
    listing_cache: ListingCache
    listing: ListingService

    @classmethod
    def build(cls, index: FileIndex, blobs: BlobStore, listing_cache: ListingCache) -> "Container":
        return cls(
            index=index,
            blobs=blobs,
            listing_cache=listing_cache,
            listing=ListingService(index, blobs, listing_cache),
        )


def build_default_container() -> Container:
    """The Raspberry Pi server: SQLite index, local disk at POC_STORAGE_PATH, 30 s listing cache."""
    from pythowncloud.config import settings
    from pythowncloud.infrastructure.repositories.local_disk import LocalDiskBlobStore
    from pythowncloud.infrastructure.repositories.sqlite_index import SqliteFileIndex
    from pythowncloud.infrastructure.repositories.ttl_cache import TTLListingCache

    return Container.build(
        index=SqliteFileIndex(),
        blobs=LocalDiskBlobStore(lambda: Path(settings.storage_path)),
        listing_cache=TTLListingCache(maxsize=256, ttl=30),
    )


# The server's container. main.py puts it in app.state; the routers' mutation
# paths still reach its cache through pythowncloud.cache until they move into
# services (issue #24, next steps).
default_container = build_default_container()
