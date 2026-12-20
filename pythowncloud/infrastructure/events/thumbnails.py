"""Keep thumbnails in step with storage changes.

An upload's thumbnail is made in the background (ThumbnailQueue), after the
response and once uploads have gone quiet. Copies get theirs lazily, on first view.
"""
import asyncio
import logging
import posixpath
from contextlib import suppress

import pythowncloud.thumbnails as thumbnails
from pythowncloud.config import settings
from pythowncloud.domain.events import EntryDeleted, EntryMoved, Event, FileStored

logger = logging.getLogger(__name__)


def _extension(path: str) -> str:
    return posixpath.splitext(path)[1].lstrip(".").lower()


def _under(path: str, folder: str) -> bool:
    return not folder or path == folder or path.startswith(folder + "/")


class ThumbnailQueue:
    """Uploaded files waiting for a thumbnail.

    start() runs one task per ffmpeg slot. Before taking a file, a task waits
    until no upload has arrived for settings.thumb_idle_seconds (the clock is
    shared by the workers), so a bulk upload keeps the CPU and the disk. The
    queue lives in memory: what a restart loses, or a full queue drops (the
    oldest first), the next scan or the first view makes.
    """

    def __init__(self, clock) -> None:
        self._clock = clock
        self._pending: dict[str, str] = {}  # path -> extension, oldest first
        self._busy = 0
        self._wake: asyncio.Event | None = None
        self._tasks: list[asyncio.Task] = []

    def __len__(self) -> int:
        return len(self._pending)

    def note_upload(self) -> None:
        """An upload arrived: background thumbnails wait thumb_idle_seconds from now."""
        self._clock.mark()

    def __contains__(self, path: str) -> bool:
        return path in self._pending

    def add(self, path: str, extension: str) -> None:
        self._pending.pop(path, None)
        self._pending[path] = extension
        while len(self._pending) > settings.thumb_queue_max:
            dropped = next(iter(self._pending))
            del self._pending[dropped]
            logger.debug("Thumbnail queue full, dropped %s (the scan makes it)", dropped)
        if self._wake is not None:
            self._wake.set()

    def discard(self, folder_or_file: str) -> None:
        """Forget a deleted file, or everything under a deleted folder."""
        for path in [p for p in self._pending if _under(p, folder_or_file)]:
            del self._pending[path]

    def move(self, source: str, dest: str) -> None:
        """A moved file, or everything under a moved folder, waits under its new path."""
        for path in [p for p in self._pending if _under(p, source)]:
            new = dest + path[len(source):]
            self._pending.pop(path)
            self._pending[new] = _extension(new)

    def start(self, workers: int) -> None:
        self._wake = asyncio.Event()
        if self._pending:
            self._wake.set()
        self._tasks = [asyncio.create_task(self._work()) for _ in range(max(1, workers))]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with suppress(asyncio.CancelledError):
                await task
        self._tasks = []
        self._wake = None
        self._pending.clear()
        self._busy = 0

    async def wait_empty(self, poll: float = 0.01) -> None:
        """Return once nothing is waiting or being made (for tests)."""
        while self._pending or self._busy:
            await asyncio.sleep(poll)

    async def _next(self) -> tuple[str, str]:
        while True:
            if not self._pending:
                self._wake.clear()
                await self._wake.wait()
                continue
            wait = settings.thumb_idle_seconds - self._clock.idle_for()
            if wait > 0:
                await asyncio.sleep(wait)
                continue
            path = next(iter(self._pending))
            return path, self._pending.pop(path)

    async def _work(self) -> None:
        while True:
            path, extension = await self._next()
            self._busy += 1
            try:
                await thumbnails.ensure_thumbnail(path, extension)
            except Exception:
                logger.warning("Thumbnail for %s failed", path, exc_info=True)
            finally:
                self._busy -= 1


def thumbnail_subscriber(queue: ThumbnailQueue):
    async def subscriber(event: Event) -> None:
        match event:
            case FileStored(path=path):
                queue.note_upload()
                queue.discard(path)
                ext = _extension(path)
                if thumbnails.is_thumbable(ext):
                    thumbnails.invalidate_thumbnail(path)
                    queue.add(path, ext)
            case EntryDeleted(path=path, is_dir=True):
                queue.discard(path)
                thumbnails.invalidate_cache_for_directory(path)
                await asyncio.to_thread(thumbnails.remove_thumbnail_tree, path)
            case EntryDeleted(path=path, is_dir=False):
                queue.discard(path)
                thumbnails.invalidate_thumbnail(path)
            case EntryMoved(source=source, dest=dest, is_dir=True):
                queue.discard(dest)
                queue.move(source, dest)
                thumbnails.invalidate_cache_for_directory(source)
                thumbnails.invalidate_cache_for_directory(dest)
                await asyncio.to_thread(thumbnails.move_thumbnail_tree, source, dest)
            case EntryMoved(source=source, dest=dest, is_dir=False):
                queue.discard(dest)
                queue.move(source, dest)
                if thumbnails.is_thumbable(_extension(dest)):
                    thumbnails.move_thumbnail(source, dest)

    return subscriber
