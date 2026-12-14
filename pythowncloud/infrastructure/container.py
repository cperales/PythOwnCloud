"""Wiring: which adapters the server uses. Hand-written, no DI framework."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from pythowncloud.application.services import (
    ListingService,
    MultipartService,
    ReconcileService,
    StorageService,
    UploadService,
)
from pythowncloud.domain.repositories import (
    BlobStore,
    FileIndex,
    ListingCache,
    MultipartStore,
    SessionStore,
    Staging,
    Thumbnails,
)
from pythowncloud.infrastructure.events.bus import InProcessEventBus, Subscriber
from pythowncloud.infrastructure.events.listing_cache import listing_cache_subscriber


@dataclass
class Container:
    index: FileIndex
    blobs: BlobStore
    listing_cache: ListingCache
    events: InProcessEventBus
    listing: ListingService
    storage: StorageService
    uploads: UploadService
    multipart: MultipartService
    reconcile: ReconcileService
    sessions: SessionStore

    @classmethod
    def build(
        cls,
        index: FileIndex,
        blobs: BlobStore,
        listing_cache: ListingCache,
        staging: Staging,
        multipart_store: MultipartStore,
        thumbnails: Thumbnails,
        sessions: SessionStore,
        subscribers: tuple[Subscriber, ...] = (),
    ) -> "Container":
        """Wire the services. The listing cache always follows the events;
        subscribers adds more (the server adds thumbnails)."""
        events = InProcessEventBus()
        events.subscribe(listing_cache_subscriber(listing_cache))
        for subscriber in subscribers:
            events.subscribe(subscriber)
        uploads = UploadService(index, blobs, staging, events)
        return cls(
            index=index,
            blobs=blobs,
            listing_cache=listing_cache,
            events=events,
            listing=ListingService(index, blobs, listing_cache),
            storage=StorageService(index, blobs, events),
            uploads=uploads,
            multipart=MultipartService(multipart_store, uploads),
            reconcile=ReconcileService(index, blobs, thumbnails, events),
            sessions=sessions,
        )


def build_default_container() -> Container:
    """The Raspberry Pi server: SQLite index, local disk at POC_STORAGE_PATH, 30 s listing cache."""
    from pythowncloud.config import settings
    from pythowncloud.infrastructure.events.thumbnails import thumbnail_subscriber
    from pythowncloud.infrastructure.repositories.local_disk import LocalDiskBlobStore
    from pythowncloud.infrastructure.repositories.local_multipart import LocalMultipartStore
    from pythowncloud.infrastructure.repositories.local_staging import LocalStaging
    from pythowncloud.infrastructure.repositories.local_thumbnails import LocalThumbnails
    from pythowncloud.infrastructure.repositories.sqlite_index import SqliteFileIndex
    from pythowncloud.infrastructure.repositories.sqlite_sessions import SqliteSessionStore
    from pythowncloud.infrastructure.repositories.ttl_cache import TTLListingCache

    return Container.build(
        index=SqliteFileIndex(),
        blobs=LocalDiskBlobStore(lambda: Path(settings.storage_path)),
        listing_cache=TTLListingCache(maxsize=256, ttl=30),
        staging=LocalStaging(),
        multipart_store=LocalMultipartStore(),
        thumbnails=LocalThumbnails(),
        sessions=SqliteSessionStore(),
        subscribers=(thumbnail_subscriber,),
    )


# The server's container. main.py puts it in app.state.
default_container = build_default_container()
