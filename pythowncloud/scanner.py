"""
The scan: reconcile the database with the filesystem and purge expired sessions.
Designed to run as a FastAPI BackgroundTask (async, non-blocking I/O).
The reconciling itself is ``ReconcileService``.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Awaitable, Callable

from pythowncloud.config import settings
from pythowncloud.infrastructure.container import default_container

if TYPE_CHECKING:
    from pythowncloud.infrastructure.container import Container

logger = logging.getLogger(__name__)

# Bound on files waiting for a hash or a thumbnail.
_QUEUE_MAXSIZE = 256


async def run_scan(container: "Container | None" = None) -> dict:
    """Scan the storage directory. Returns a summary dict."""
    if container is None:
        container = default_container
    if not container.index.available:
        logger.warning("Scan requested but DB pool is not available")
        return {"error": "Database unavailable"}

    started = time.monotonic()
    counts = await container.reconcile.run(
        hash_workers=settings.scan_hash_workers,
        thumb_workers=settings.thumb_max_concurrent,
        queue_size=_QUEUE_MAXSIZE,
    )
    purged = await container.sessions.purge_expired()

    duration = round(time.monotonic() - started, 1)
    logger.info(
        "Scan complete in %.1fs: scanned=%d updated=%d deleted=%d thumbs=%d thumb_failures=%d "
        "errors=%d sessions_purged=%d",
        duration, counts["scanned"], counts["updated"], counts["deleted"],
        counts["thumbnails"], counts["thumbnail_failures"], counts["errors"], purged,
    )
    return {
        "duration_seconds": duration,
        "scanned": counts["scanned"],
        "updated": counts["updated"],
        "deleted_from_db": counts["deleted"],
        "thumbnails_generated": counts["thumbnails"],
        "thumbnail_failures": counts["thumbnail_failures"],
        "orphan_thumbnails_removed": counts["orphans"],
        "errors": counts["errors"],
        "sessions_purged": purged,
    }


async def run_and_record(
    container: "Container", scan: "Callable[[Container], Awaitable[dict]]"
) -> None:
    """Run scan and keep its outcome for ``GET /api/scan``.

    The caller starts it with ``container.coordination.scan.try_start()`` first,
    so no other scan (in any worker) can start in between; it is finished here.
    """
    result: dict = {"error": "cancelled"}
    try:
        try:
            result = await scan(container)
        except Exception as e:
            logger.exception("Scan failed")
            result = {"error": f"{type(e).__name__}: {e}"}
    finally:
        # Recorded before the flag clears, so "idle" always comes with this scan's result.
        container.coordination.scan.finish({
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "result": result,
        })
