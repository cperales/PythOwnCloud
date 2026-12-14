"""
Filesystem scanner — walks STORAGE and reconciles it with the database.
Designed to run as a FastAPI BackgroundTask (async, non-blocking I/O).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

from pythowncloud.config import settings
import pythowncloud.db as db
import pythowncloud.thumbnails as thumbnails

logger = logging.getLogger(__name__)


def _checksum_sync(filepath: Path) -> tuple[str, str]:
    h = hashlib.sha256()
    m = hashlib.md5()
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
            m.update(chunk)
    return h.hexdigest(), m.hexdigest()


async def _compute_checksum(filepath: Path) -> tuple[str, str]:
    """Compute SHA-256 and MD5 in a thread pool to avoid blocking the event loop."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _checksum_sync, filepath)


# Bound on files waiting for a hash or a thumbnail. Once full, the walk waits
# for the workers, so memory stays flat however many new files there are.
_QUEUE_MAXSIZE = 256

_DONE = None  # end-of-work marker put on a queue once per worker


async def _drain(queue: asyncio.Queue, handle, counts: dict) -> None:
    """
    Worker loop: run ``handle`` on each item until the end marker.
    A worker never dies on a bad item: a dead worker would leave the walk
    blocked forever on a full queue.
    """
    while (item := await queue.get()) is not _DONE:
        try:
            await handle(item)
        except Exception:
            logger.exception("Scan error on %s", item)
            counts["errors"] += 1


async def run_scan() -> dict:
    """
    Walk the storage directory, compare mtime+size against DB rows,
    upsert changed/new entries, delete stale DB rows.
    Returns a summary dict.

    Work runs in three stages joined by bounded queues:
      walk -> ``scan_hash_workers`` metadata workers (stat, checksum, upsert)
           -> ``thumb_max_concurrent`` thumbnail workers (ffmpeg)
    With one metadata worker the disk is read one file at a time, as before;
    thumbnails no longer hold up the walk and use every allowed ffmpeg slot.
    """
    storage = Path(settings.storage_path)
    if db.get_pool() is None:
        logger.warning("Scan requested but DB pool is not available")
        return {"error": "Database unavailable"}

    started = time.monotonic()
    counts = {"scanned": 0, "updated": 0, "errors": 0, "thumbs": 0}
    seen_paths: list[str] = []

    hash_workers = max(1, settings.scan_hash_workers)
    thumb_workers = max(1, settings.thumb_max_concurrent)
    entries: asyncio.Queue = asyncio.Queue(maxsize=_QUEUE_MAXSIZE)
    thumb_jobs: asyncio.Queue = asyncio.Queue(maxsize=_QUEUE_MAXSIZE)

    async def process_entry(fspath: Path) -> None:
        try:
            stat = fspath.stat()
            rel_path = str(fspath.relative_to(storage))
            existing = await db.get_file_row(rel_path)
            mtime = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
            is_dir = fspath.is_dir()

            needs_update = (
                existing is None
                or existing["size"] != stat.st_size
                or datetime.fromisoformat(existing["modified_at"]) != mtime
            )

            if needs_update:
                if is_dir:
                    checksum = ""
                    md5_val = ""
                else:
                    checksum, md5_val = await _compute_checksum(fspath)
                ext = fspath.suffix.lstrip(".").lower() or None
                await db.upsert_file(
                    path=rel_path,
                    filename=fspath.name,
                    extension=ext,
                    size=stat.st_size,
                    checksum=checksum,
                    is_dir=is_dir,
                    modified_at=mtime,
                    md5=md5_val,
                )
                counts["updated"] += 1

            if not is_dir:
                ext = fspath.suffix.lstrip(".").lower()
                if (
                    thumbnails.is_thumbable(ext)
                    and not thumbnails.thumbnail_exists(rel_path)
                    and stat.st_size <= settings.thumb_max_source_bytes
                ):
                    await thumb_jobs.put((fspath, rel_path, ext))
        except (PermissionError, OSError) as e:
            logger.warning("Scan error on %s: %s", fspath, e)
            counts["errors"] += 1

    async def make_thumbnail(job: tuple[Path, str, str]) -> None:
        fspath, rel_path, ext = job
        ok = await thumbnails.generate_thumbnail(
            fspath, thumbnails.thumb_path_for(rel_path), ext
        )
        if ok:
            counts["thumbs"] += 1
            if counts["thumbs"] % 50 == 0:
                logger.info("Thumbnails: %d generated so far...", counts["thumbs"])

    thumb_tasks = [
        asyncio.create_task(_drain(thumb_jobs, make_thumbnail, counts))
        for _ in range(thumb_workers)
    ]
    entry_tasks = [
        asyncio.create_task(_drain(entries, process_entry, counts))
        for _ in range(hash_workers)
    ]
    try:
        for fspath in storage.rglob("*"):
            # Skip hidden files/directories
            if any(part.startswith(".") for part in fspath.relative_to(storage).parts):
                continue
            seen_paths.append(str(fspath.relative_to(storage)))
            counts["scanned"] += 1
            await entries.put(fspath)
        for _ in entry_tasks:
            await entries.put(_DONE)
        await asyncio.gather(*entry_tasks)
        for _ in thumb_tasks:
            await thumb_jobs.put(_DONE)
        await asyncio.gather(*thumb_tasks)
    finally:
        for task in (*entry_tasks, *thumb_tasks):
            task.cancel()

    scanned = counts["scanned"]
    updated = counts["updated"]
    errors = counts["errors"]
    thumbs_generated = counts["thumbs"]

    deleted = await db.delete_files_not_in(seen_paths)

    # Clean orphan thumbnails
    thumbs_dir = settings.thumbnails_path
    orphans_removed = 0
    if thumbs_dir.exists():
        for tp in thumbs_dir.rglob("*.webp"):
            # Derive original rel_path from thumbnail path
            rel_thumb = str(tp.relative_to(thumbs_dir))
            # Remove .webp suffix to get original rel_path
            rel_original = rel_thumb.removesuffix(".webp")
            if rel_original not in seen_paths:
                tp.unlink(missing_ok=True)
                thumbnails.invalidate_thumbnail(rel_original)
                orphans_removed += 1
        if orphans_removed:
            logger.info("Removed %d orphan thumbnails", orphans_removed)

    purged = await db.purge_expired_sessions()

    duration = round(time.monotonic() - started, 1)
    logger.info(
        "Scan complete in %.1fs: scanned=%d updated=%d deleted=%d thumbs=%d errors=%d sessions_purged=%d",
        duration, scanned, updated, deleted, thumbs_generated, errors, purged,
    )
    return {
        "duration_seconds": duration,
        "scanned": scanned,
        "updated": updated,
        "deleted_from_db": deleted,
        "thumbnails_generated": thumbs_generated,
        "orphan_thumbnails_removed": orphans_removed,
        "errors": errors,
        "sessions_purged": purged,
    }
