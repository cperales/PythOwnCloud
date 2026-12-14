"""File API: GET, PUT, DELETE /files/*, POST /files/move, GET /health."""
import hashlib
import logging
import mimetypes
import os
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pythowncloud.responses import DisconnectAwareFileResponse
from starlette.requests import ClientDisconnect

from pythowncloud.config import settings
from pythowncloud.auth import verify_api_key_or_session
from pythowncloud.models import DirectoryListing, FileInfo, MoveRequest, UploadResponse
from pythowncloud.helpers import declared_content_length, get_storage, safe_path
from pythowncloud.cache import invalidate_listing_cache
from pythowncloud.application.services import ListingService, StorageService
from pythowncloud.domain.exceptions import (
    AlreadyExists,
    InvalidPath,
    IsAFolder,
    NotFound,
    StorageError,
)
from pythowncloud.infrastructure.handlers.dependencies import get_listing, get_storage_service
from pythowncloud.uploads import finalize_upload_async, new_temp_path
import pythowncloud.db as db
import pythowncloud.thumbnails as thumbnails

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/health")
async def health():
    storage = get_storage()
    return {
        "status": "ok",
        "storage": str(storage),
        "writable": os.access(storage, os.W_OK),
        "db": db.get_pool() is not None,
    }


@router.get("/files/", response_model=DirectoryListing)
async def list_root(
    _key: str = Depends(verify_api_key_or_session),
    listing: ListingService = Depends(get_listing),
):
    return await get_file("", _key=_key, listing=listing)


@router.get("/files/{file_path:path}", response_model=None)
async def get_file(
    file_path: str,
    _key: str = Depends(verify_api_key_or_session),
    listing: ListingService = Depends(get_listing),
):
    target = safe_path(file_path)
    if not target.exists():
        raise HTTPException(status_code=404, detail="Not found")
    if target.is_dir():
        rel = str(target.relative_to(get_storage()))
        try:
            entries = await listing.list_folder(rel)
        except StorageError:
            raise HTTPException(status_code=404, detail="Not found")
        items = [
            FileInfo(
                name=e.name,
                path=e.path,
                size=0 if e.is_dir else e.size,
                is_dir=e.is_dir,
                modified=e.modified_at.isoformat(),
                checksum=None if e.is_dir else (e.checksum or None),
            )
            for e in entries
        ]
        return DirectoryListing(path=rel, items=items, total=len(items))
    media_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    return DisconnectAwareFileResponse(path=str(target), media_type=media_type, filename=target.name)


@router.put("/files/{file_path:path}")
async def upload_file(
    file_path: str,
    request: Request,
    _auth: str = Depends(verify_api_key_or_session),
):
    target = safe_path(file_path, allow_root=False)
    if target.is_dir():
        raise HTTPException(status_code=400, detail="Cannot overwrite a directory")
    target.parent.mkdir(parents=True, exist_ok=True)
    size = 0
    h = hashlib.sha256()
    m = hashlib.md5()
    try:
        declared = declared_content_length(request.headers)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid Content-Length header")
    # Stream to a temp file: an interrupted upload must never touch an existing file
    temp_file = new_temp_path()
    try:
        try:
            with open(temp_file, "wb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > settings.max_upload_bytes:
                        raise HTTPException(status_code=413, detail="File exceeds maximum upload size")
                    f.write(chunk)
                    h.update(chunk)
                    m.update(chunk)
        except ClientDisconnect:
            logger.warning("Client disconnected during upload of %s", file_path)
            raise HTTPException(status_code=400, detail="Client disconnected during upload")

        # Verify Content-Length matches received size
        if declared is not None and size != declared:
            logger.warning(
                "REST PUT Content-Length mismatch for %s: declared=%d, received=%d",
                file_path, declared, size,
            )
            raise HTTPException(
                status_code=400,
                detail=f"Expected {declared} bytes but received {size} bytes",
            )

        await finalize_upload_async(temp_file, target)
    finally:
        # No-op after a successful move; removes the partial file on any failure
        temp_file.unlink(missing_ok=True)
    if db.get_pool() is not None:
        try:
            mtime = datetime.fromtimestamp(target.stat().st_mtime, tz=timezone.utc)
            ext = target.suffix.lstrip(".").lower() or None
            await db.upsert_file(
                path=str(target.relative_to(get_storage())),
                filename=target.name,
                extension=ext,
                size=size,
                checksum=h.hexdigest(),
                is_dir=False,
                modified_at=mtime,
                md5=m.hexdigest(),
            )
        except Exception:
            logger.warning("DB upsert failed after upload of %s", file_path, exc_info=True)
    rel = str(target.relative_to(get_storage()))
    ext_lower = target.suffix.lstrip(".").lower()
    thumbnails.record_upload()
    if thumbnails.is_thumbable(ext_lower) and not thumbnails.should_defer_thumbnail():
        try:
            thumbnails.invalidate_thumbnail(rel)
            await thumbnails.ensure_thumbnail(rel, ext_lower)
        except Exception:
            logger.warning("Thumbnail generation failed for %s", file_path, exc_info=True)
    elif thumbnails.is_thumbable(ext_lower):
        thumbnails.invalidate_thumbnail(rel)
    invalidate_listing_cache(rel)
    return UploadResponse(
        path=str(target.relative_to(get_storage())),
        size=size,
        checksum=h.hexdigest(),
        message="uploaded",
    )


@router.delete("/files/{file_path:path}")
async def delete_file(
    file_path: str,
    _auth: str = Depends(verify_api_key_or_session),
    storage: StorageService = Depends(get_storage_service),
):
    try:
        entry = await storage.delete(file_path, only="file")
    except InvalidPath as e:
        raise HTTPException(status_code=403, detail=str(e))
    except NotFound:
        raise HTTPException(status_code=404, detail="Not found")
    except IsAFolder:
        raise HTTPException(status_code=400, detail="Directory deletion not allowed via API (safety)")
    return {"path": file_path, "size": entry.size, "message": "deleted"}


@router.post("/files/move")
async def move_file(
    req: MoveRequest,
    _auth: str = Depends(verify_api_key_or_session),
    storage: StorageService = Depends(get_storage_service),
):
    source_path = req.source.strip("/")
    dest_path = req.destination.strip("/")
    try:
        moved = await storage.move(source_path, dest_path)
    except InvalidPath as e:
        raise HTTPException(status_code=403, detail=str(e))
    except NotFound:
        raise HTTPException(status_code=404, detail="Source not found")
    except AlreadyExists:
        raise HTTPException(status_code=409, detail="Destination already exists")
    if moved is None:
        return {"source": source_path, "destination": dest_path, "message": "same path"}
    return {"source": source_path, "destination": dest_path, "message": "moved"}
