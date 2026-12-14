"""Bring the index in line with what is really in storage (the scan).

It runs in three stages joined by bounded queues:
walk -> workers that stat, hash and index -> workers that make thumbnails.
Uploads and other changes go on meanwhile, so nothing is written or removed
on the strength of what was seen earlier without looking again.
"""
from __future__ import annotations

import asyncio
import logging
import posixpath
from typing import Awaitable, Callable

from pythowncloud.domain.entities import Folder, StoredFile
from pythowncloud.domain.events import IndexReconciled
from pythowncloud.domain.repositories import (
    BlobStore, EventPublisher, FileIndex, ThumbnailResult, Thumbnails,
)

logger = logging.getLogger(__name__)

_DONE = None  # end-of-work marker put on a queue once per worker


async def _drain(
    queue: asyncio.Queue, handle: Callable[[str], Awaitable[None]], counts: dict
) -> None:
    """Worker loop: run handle on each path until the end marker.

    A worker never dies on a bad item: a dead worker would leave the walk
    blocked forever on a full queue.
    """
    while (path := await queue.get()) is not _DONE:
        try:
            await handle(path)
        except Exception:
            logger.exception("Scan error on %s", path)
            counts["errors"] += 1


class ReconcileService:
    def __init__(
        self, index: FileIndex, blobs: BlobStore, thumbnails: Thumbnails, events: EventPublisher
    ) -> None:
        self.index = index
        self.blobs = blobs
        self.thumbnails = thumbnails
        self.events = events

    async def run(
        self, *, hash_workers: int = 1, thumb_workers: int = 1, queue_size: int = 256
    ) -> dict[str, int]:
        """Index new and changed files and folders, make missing thumbnails,
        then drop the entries and thumbnails of what is gone. Returns counts.

        queue_size bounds the files waiting for a worker, so memory stays flat
        however many new files there are. IndexReconciled is published even
        when the scan fails, since it may have changed the index by then.
        """
        counts = dict.fromkeys(
            (
                "scanned", "updated", "deleted", "thumbnails", "thumbnail_failures",
                "orphans", "errors",
            ),
            0,
        )
        try:
            seen = await self._index_storage(
                counts, max(1, hash_workers), max(1, thumb_workers), queue_size
            )
            await self._drop_gone(seen, counts)
        finally:
            await self.events.publish(IndexReconciled())
        return counts

    async def _index_storage(
        self, counts: dict, hash_workers: int, thumb_workers: int, queue_size: int
    ) -> set[str]:
        """Walk storage and index it. Returns the paths the walk saw."""
        entries: asyncio.Queue = asyncio.Queue(maxsize=queue_size)
        thumb_jobs: asyncio.Queue = asyncio.Queue(maxsize=queue_size)

        async def index_entry(path: str) -> None:
            await self._index_entry(path, thumb_jobs, counts)

        async def make_thumbnail(path: str) -> None:
            result = await self.thumbnails.generate(path)
            if result is ThumbnailResult.MADE:
                counts["thumbnails"] += 1
                if counts["thumbnails"] % 50 == 0:
                    logger.info("Thumbnails: %d generated so far...", counts["thumbnails"])
            elif result is ThumbnailResult.FAILED:
                # The adapter has logged which file and why; NONE (nothing to show) is no failure
                counts["thumbnail_failures"] += 1

        thumb_tasks = [
            asyncio.create_task(_drain(thumb_jobs, make_thumbnail, counts))
            for _ in range(thumb_workers)
        ]
        entry_tasks = [
            asyncio.create_task(_drain(entries, index_entry, counts))
            for _ in range(hash_workers)
        ]
        seen: set[str] = set()
        try:
            for path in self.blobs.walk():
                seen.add(path)
                counts["scanned"] += 1
                await entries.put(path)
            for _ in entry_tasks:
                await entries.put(_DONE)
            await asyncio.gather(*entry_tasks)
            for _ in thumb_tasks:
                await thumb_jobs.put(_DONE)
            await asyncio.gather(*thumb_tasks)
        finally:
            for task in (*entry_tasks, *thumb_tasks):
                task.cancel()
        return seen

    async def _index_entry(self, path: str, thumb_jobs: asyncio.Queue, counts: dict) -> None:
        try:
            stat = await self.blobs.stat(path)
            if stat is None:
                return  # deleted since the walk saw it
            known = await self.index.get(path)
            name = posixpath.basename(path)
            entry = None
            if stat.is_dir:
                if not (isinstance(known, Folder) and known.modified_at == stat.modified_at):
                    entry = Folder(path=path, name=name, modified_at=stat.modified_at)
            else:
                # Same size and time as indexed: the contents are taken to be the same
                unchanged = isinstance(known, StoredFile) and known.describes(stat.size, stat.modified_at)
                if not (unchanged and known.md5):  # rows from before the md5 column have none
                    sha256, md5 = await self.blobs.hash(path)
                    if await self.blobs.stat(path) != stat:
                        return  # changed while hashing: whoever changed it, or the next scan, indexes it
                    if unchanged and known.checksum and known.checksum != sha256:
                        # Damage, not an edit: an MD5 of these bytes would vouch for them
                        logger.warning(
                            "Contents of %s changed but its size and time did not (damaged?). "
                            "Its index entry is kept: restore the file, or touch it to accept it",
                            path,
                        )
                        counts["errors"] += 1
                    else:
                        entry = StoredFile(
                            path=path, name=name, size=stat.size, modified_at=stat.modified_at,
                            checksum=sha256, md5=md5,
                            extension=posixpath.splitext(path)[1].lstrip(".").lower() or None,
                        )
            if entry is not None:
                # Look again, with no await before the write: a folder or file
                # deleted while we were busy must not come back
                now = await self.blobs.stat(path)
                if now is None or now.is_dir != stat.is_dir:
                    return
                await self.index.upsert(entry)
                counts["updated"] += 1
            if not stat.is_dir and self.thumbnails.wanted(path, stat.size):
                await thumb_jobs.put(path)
        except OSError as e:
            logger.warning("Scan error on %s: %s", path, e)
            counts["errors"] += 1

    async def _drop_gone(self, seen: set[str], counts: dict) -> None:
        """Remove the entries and thumbnails of files that are no longer there."""
        thumbnails = [p for p in await self.thumbnails.paths() if p not in seen]
        entries = [p for p in await self.index.paths() if p not in seen]
        if not thumbnails and not entries:
            return
        # Look again: files added while the scan ran were not seen by the first
        # walk. In a thread, so requests go on; what they add meanwhile is not in
        # the lists above, so it is never removed.
        current = await asyncio.to_thread(lambda: set(self.blobs.walk()))
        counts["deleted"] = await self.index.remove([p for p in entries if p not in current])
        for path in thumbnails:
            if path not in current:
                self.thumbnails.remove(path)
                counts["orphans"] += 1
        if counts["orphans"]:
            logger.info("Removed %d orphan thumbnails", counts["orphans"])
