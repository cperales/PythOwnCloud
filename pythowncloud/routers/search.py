"""API search and scan endpoints."""
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request

from pythowncloud.auth import verify_api_key
import pythowncloud.db as db
import pythowncloud.scanner as scanner

logger = logging.getLogger(__name__)

router = APIRouter()

_scan_running = False
# Summary of the last finished scan, so it can be read back whatever the log level.
_last_scan: dict | None = None


@router.get("/api/search")
async def search_files(
    q: str | None = None,
    extension: str | None = None,
    modified_after: datetime | None = None,
    modified_before: datetime | None = None,
    limit: int = 100,
    _key: str = Depends(verify_api_key),
):
    if db.get_pool() is None:
        raise HTTPException(status_code=503, detail="Database not configured")
    results = await db.search_files(q, extension, modified_after, modified_before, limit)
    return {"results": results, "total": len(results)}


@router.post("/api/scan")
async def trigger_scan(
    request: Request,
    background_tasks: BackgroundTasks,
    _key: str = Depends(verify_api_key),
):
    global _scan_running
    if _scan_running:
        raise HTTPException(status_code=409, detail="Scan already in progress")
    if db.get_pool() is None:
        raise HTTPException(status_code=503, detail="Database not configured")

    _scan_running = True

    async def _run_and_clear():
        global _scan_running, _last_scan
        try:
            try:
                result = await scanner.run_scan()
            except Exception as e:
                logger.exception("Scan failed")
                result = {"error": f"{type(e).__name__}: {e}"}
            # Recorded before the flag clears, so "idle" always comes with this scan's result.
            _last_scan = {
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "result": result,
            }
        finally:
            request.app.state.container.listing_cache.clear()
            _scan_running = False

    background_tasks.add_task(_run_and_clear)
    return {"message": "Scan started", "status": "running"}


@router.get("/api/scan")
async def scan_status(_key: str = Depends(verify_api_key)):
    """Whether a scan is running, and the summary of the last one to finish."""
    return {
        "status": "running" if _scan_running else "idle",
        "last_scan": _last_scan,
    }
