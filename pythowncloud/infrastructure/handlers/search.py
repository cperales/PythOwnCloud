"""API search and scan endpoints."""
from dataclasses import asdict
from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request

from pythowncloud.auth import verify_api_key
from pythowncloud.domain.repositories import FileIndex
from pythowncloud.infrastructure.handlers.dependencies import get_index
import pythowncloud.scanner as scanner

router = APIRouter()


@router.get("/api/search")
async def search_files(
    q: str | None = None,
    extension: str | None = None,
    modified_after: datetime | None = None,
    modified_before: datetime | None = None,
    limit: int = 100,
    _key: str = Depends(verify_api_key),
    index: FileIndex = Depends(get_index),
):
    if not index.available:
        raise HTTPException(status_code=503, detail="Database not configured")
    results = await index.search(q, extension, modified_after, modified_before, limit)
    return {"results": [asdict(r) for r in results], "total": len(results)}


@router.post("/api/scan")
async def trigger_scan(
    request: Request,
    background_tasks: BackgroundTasks,
    _key: str = Depends(verify_api_key),
    index: FileIndex = Depends(get_index),
):
    container = request.app.state.container
    if container.scan_running:
        raise HTTPException(status_code=409, detail="Scan already in progress")
    if not index.available:
        raise HTTPException(status_code=503, detail="Database not configured")

    container.scan_running = True

    background_tasks.add_task(scanner.run_and_record, container, scanner.run_scan)
    return {"message": "Scan started", "status": "running"}


@router.get("/api/scan")
async def scan_status(request: Request, _key: str = Depends(verify_api_key)):
    """Whether a scan is running, and the summary of the last one to finish."""
    container = request.app.state.container
    return {
        "status": "running" if container.scan_running else "idle",
        "last_scan": container.last_scan,
    }
