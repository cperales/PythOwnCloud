"""Wiring: which adapters the server uses. Hand-written, no DI framework."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from pythowncloud.application.services import (
    ListingService,
    MultipartService,
    ReconcileService,
    StorageService,
    UploadService,
)
from pythowncloud.application.services.uploads import DEFAULT_BUFFER_BYTES
from pythowncloud.domain.repositories import (
    BlobStore,
    FileIndex,
    ListingCache,
    MultipartStore,
    SessionStore,
    Staging,
    Thumbnails,
)
from pythowncloud.infrastructure.coordination import Coordination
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
    coordination: Coordination = field(default_factory=lambda: Coordination.local(2, 2))
    startup_hook: Callable[["Container"], Awaitable[None]] | None = None
    shutdown_hook: Callable[["Container"], Awaitable[None]] | None = None
    cleanup_task: asyncio.Task | None = field(default=None, init=False, repr=False)
    # The server's background upload thumbnails (events.thumbnails.ThumbnailQueue)
    thumbnail_queue: object | None = field(default=None, init=False, repr=False)

    async def startup(self) -> None:
        """Open the adapters' resources. The in-memory container has none."""
        if self.startup_hook is not None:
            await self.startup_hook(self)

    async def shutdown(self) -> None:
        """Stop background work and close the adapters' resources."""
        if self.cleanup_task is not None:
            self.cleanup_task.cancel()
            with suppress(asyncio.CancelledError):
                await self.cleanup_task
            self.cleanup_task = None
        if self.shutdown_hook is not None:
            await self.shutdown_hook(self)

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
        coordination: Coordination | None = None,
        subscribers: tuple[Subscriber, ...] = (),
        startup_hook: Callable[["Container"], Awaitable[None]] | None = None,
        shutdown_hook: Callable[["Container"], Awaitable[None]] | None = None,
        upload_buffer_bytes: int = DEFAULT_BUFFER_BYTES,
    ) -> "Container":
        """Wire the services. The listing cache always follows the events;
        subscribers adds more (the server adds thumbnails)."""
        events = InProcessEventBus()
        events.subscribe(listing_cache_subscriber(listing_cache))
        for subscriber in subscribers:
            events.subscribe(subscriber)
        uploads = UploadService(index, blobs, staging, events, buffer_bytes=upload_buffer_bytes)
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
            coordination=coordination if coordination is not None else Coordination.local(2, 2),
            startup_hook=startup_hook,
            shutdown_hook=shutdown_hook,
        )


async def _start_server(container: Container) -> None:
    """Open the DB, create the schema and cache dirs, start upload cleanup."""
    import pythowncloud.db as db
    from pythowncloud import thumbnails
    from pythowncloud.config import settings
    from pythowncloud.infrastructure.repositories.local_staging import periodic_upload_cleanup

    coordination = container.coordination
    if coordination.lock_dir is not None:
        coordination.lock_dir.mkdir(parents=True, exist_ok=True)
    thumbnails.use_slots(coordination.ffmpeg_slots)
    await db.create_pool()
    await db.init_schema()
    # Ensure upload staging and thumbnail directories exist
    # (both may live on separate, faster storage via POC_TUS_UPLOAD_DIR / POC_THUMBNAILS_DIR)
    settings.tus_upload_path.mkdir(parents=True, exist_ok=True)
    settings.thumbnails_path.mkdir(parents=True, exist_ok=True)
    # Schedule recurring cleanup of abandoned uploads as a background task
    container.cleanup_task = asyncio.create_task(periodic_upload_cleanup(coordination.exclusive))


async def _stop_server(container: Container) -> None:
    import pythowncloud.db as db

    await db.close_pool()


def build_default_container() -> Container:
    """The Raspberry Pi server: SQLite index, local disk at POC_STORAGE_PATH, 30 s listing cache."""
    from pythowncloud.config import settings
    from pythowncloud.infrastructure.events.thumbnails import ThumbnailQueue, thumbnail_subscriber
    from pythowncloud.infrastructure.repositories.local_disk import LocalDiskBlobStore
    from pythowncloud.infrastructure.repositories.local_multipart import LocalMultipartStore
    from pythowncloud.infrastructure.repositories.local_staging import LocalStaging
    from pythowncloud.infrastructure.repositories.local_thumbnails import LocalThumbnails
    from pythowncloud.infrastructure.repositories.sqlite_index import SqliteFileIndex
    from pythowncloud.infrastructure.repositories.sqlite_sessions import SqliteSessionStore
    from pythowncloud.infrastructure.repositories.ttl_cache import (
        SharedTTLListingCache,
        TTLListingCache,
    )

    slots = (settings.s3_max_concurrent_uploads, settings.thumb_max_concurrent)
    if settings.workers > 1:
        # Several uvicorn workers: share the state through lock files
        coordination = Coordination.files(settings.lock_path, *slots)
        listing_cache = SharedTTLListingCache(settings.lock_path, maxsize=256, ttl=30)
    else:
        coordination = Coordination.local(*slots)
        listing_cache = TTLListingCache(maxsize=256, ttl=30)

    # Upload thumbnails are made in the background, once uploads go quiet
    thumbnail_queue = ThumbnailQueue(coordination.upload_clock)

    async def start(container: Container) -> None:
        await _start_server(container)
        thumbnail_queue.start(settings.thumb_max_concurrent)

    async def stop(container: Container) -> None:
        await thumbnail_queue.stop()
        await _stop_server(container)

    container = Container.build(
        index=SqliteFileIndex(),
        blobs=LocalDiskBlobStore(lambda: Path(settings.storage_path)),
        listing_cache=listing_cache,
        staging=LocalStaging(on_write=coordination.upload_clock.mark),
        multipart_store=LocalMultipartStore(lock=coordination.multipart_lock),
        coordination=coordination,
        thumbnails=LocalThumbnails(),
        sessions=SqliteSessionStore(),
        subscribers=(thumbnail_subscriber(thumbnail_queue),),
        startup_hook=start,
        shutdown_hook=stop,
        upload_buffer_bytes=settings.upload_buffer_bytes,
    )
    container.thumbnail_queue = thumbnail_queue
    return container


def build_memory_container() -> Container:
    """In-memory adapters: no disk, no database, no cleanup task."""
    from pythowncloud.infrastructure.repositories.memory import (
        InMemoryBlobStore,
        InMemoryFileIndex,
        InMemoryMultipartStore,
        InMemorySessionStore,
        InMemoryStaging,
        InMemoryThumbnails,
    )
    from pythowncloud.infrastructure.repositories.ttl_cache import TTLListingCache

    return Container.build(
        index=InMemoryFileIndex(),
        blobs=InMemoryBlobStore(),
        listing_cache=TTLListingCache(),
        staging=InMemoryStaging(),
        multipart_store=InMemoryMultipartStore(),
        thumbnails=InMemoryThumbnails(),
        sessions=InMemorySessionStore(),
    )


# The server's container. main.py puts it in app.state.
default_container = build_default_container()
