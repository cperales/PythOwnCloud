"""Keep thumbnails in step with storage changes. Copies get theirs lazily, on first view."""
import asyncio
import posixpath

import pythowncloud.thumbnails as thumbnails
from pythowncloud.domain.events import EntryDeleted, EntryMoved, Event, FileStored


async def thumbnail_subscriber(event: Event) -> None:
    match event:
        case FileStored(path=path):
            ext = posixpath.splitext(path)[1].lstrip(".").lower()
            thumbnails.record_upload()
            if thumbnails.is_thumbable(ext):
                thumbnails.invalidate_thumbnail(path)
                # In a bulk upload the thumbnail is left for later (first view or scan)
                if not thumbnails.should_defer_thumbnail():
                    await thumbnails.ensure_thumbnail(path, ext)
        case EntryDeleted(path=path, is_dir=True):
            thumbnails.invalidate_cache_for_directory(path)
            await asyncio.to_thread(thumbnails.remove_thumbnail_tree, path)
        case EntryDeleted(path=path, is_dir=False):
            thumbnails.invalidate_thumbnail(path)
        case EntryMoved(source=source, dest=dest, is_dir=True):
            thumbnails.invalidate_cache_for_directory(source)
            thumbnails.invalidate_cache_for_directory(dest)
            await asyncio.to_thread(thumbnails.move_thumbnail_tree, source, dest)
        case EntryMoved(source=source, dest=dest, is_dir=False):
            ext = posixpath.splitext(dest)[1].lstrip(".").lower()
            if thumbnails.is_thumbable(ext):
                thumbnails.move_thumbnail(source, dest)
