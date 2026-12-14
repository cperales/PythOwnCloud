"""Keep the listing cache in step with storage changes."""
from pythowncloud.domain.events import (
    EntryCopied,
    EntryDeleted,
    EntryMoved,
    Event,
    FileStored,
    FolderCreated,
    IndexReconciled,
)
from pythowncloud.domain.repositories import ListingCache


def listing_cache_subscriber(cache: ListingCache):
    async def on_event(event: Event) -> None:
        match event:
            case FolderCreated(path=path) | EntryDeleted(path=path) | FileStored(path=path):
                cache.invalidate(path)
            case EntryMoved(source=source, dest=dest):
                cache.invalidate(source)
                cache.invalidate(dest)
            case EntryCopied(dest=dest):
                cache.invalidate(dest)
            case IndexReconciled():
                cache.clear()
    return on_event
