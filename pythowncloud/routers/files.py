"""File API: GET, PUT, DELETE /files/*, POST /files/move, GET /health."""
import hashlib
import logging
import mimetypes
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from pythowncloud.responses import DisconnectAwareFileResponse
from starlette.requests import ClientDisconnect

from pythowncloud.config import settings
from pythowncloud.auth import verify_api_key_or_session
from pythowncloud.models import DirectoryListing, FileInfo, MoveRequest, UploadResponse
from pythowncloud.helpers import declared_content_length, get_storage, safe_path, file_info
from pythowncloud.cache import invalidate_listing_cache
from pythowncloud.application.services import ListingService
from pythowncloud.domain.exceptions import StorageError
from pythowncloud.infrastructure.handlers.dependencies import get_listing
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
        if entries:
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
        # Nothing indexed here (no database, or a folder not scanned yet): list the disk
        items = []
        for child in sorted(target.iterdir()):
            if child.name.startswith("."):
                continue
            try:
                items.append(file_info(child))
            except PermissionError:
                continue
        return DirectoryListing(
            path=str(target.relative_to(get_storage())),
            items=items,
            total=len(items),
        )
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
async def delete_file(file_path: str, _auth: str = Depends(verify_api_key_or_session)):
    target = safe_path(file_path, allow_root=False)
    if not target.exists():
        raise HTTPException(status_code=404, detail="Not found")
    if target.is_dir():
        raise HTTPException(
            status_code=400,
            detail="Directory deletion not allowed via API (safety)",
        )
    size = target.stat().st_size
    rel = str(target.relative_to(get_storage()))
    target.unlink()
    try:
        thumbnails.invalidate_thumbnail(rel)
    except Exception:
        logger.warning("Thumbnail cleanup failed for %s", file_path, exc_info=True)
    if db.get_pool() is not None:
        try:
            await db.delete_file_row(str(target.relative_to(get_storage())))
        except Exception:
            logger.warning("DB delete failed after removal of %s", file_path, exc_info=True)
    # After the DB write: a listing in between would cache the old rows again
    invalidate_listing_cache(rel)
    return {"path": file_path, "size": size, "message": "deleted"}


@router.post("/files/move")
async def move_file(req: MoveRequest, _auth: str = Depends(verify_api_key_or_session)):
    source_path = req.source.strip("/")
    dest_path = req.destination.strip("/")
    source = safe_path(source_path, allow_root=False)
    dest = safe_path(dest_path, allow_root=False)
    if not source.exists():
        raise HTTPException(status_code=404, detail="Source not found")
    if source.resolve() == dest.resolve():
        return {"source": source_path, "destination": dest_path, "message": "same path"}
    if dest.exists():
        raise HTTPException(status_code=409, detail="Destination already exists")
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Before the move: afterwards the source path is gone and is_dir() is False
    source_is_dir = source.is_dir()
    shutil.move(str(source), str(dest))
    storage = get_storage()
    rel_source = str(source.relative_to(storage))
    rel_dest = str(dest.relative_to(storage))
    if db.get_pool() is not None:
        try:
            if source_is_dir:
                await db.move_directory_rows(rel_source, rel_dest)
            else:
                await db.move_file_row(rel_source, rel_dest)
        except Exception:
            logger.warning("DB move failed for %s -> %s", rel_source, rel_dest, exc_info=True)
    # After the DB write: a listing in between would cache the old rows again
    invalidate_listing_cache(rel_source)
    invalidate_listing_cache(rel_dest)
    try:
        ext = Path(rel_dest).suffix.lstrip(".").lower()
        if thumbnails.is_thumbable(ext):
            thumbnails.move_thumbnail(rel_source, rel_dest)
    except Exception:
        logger.warning("Thumbnail move failed for %s -> %s", rel_source, rel_dest, exc_info=True)
    return {"source": source_path, "destination": dest_path, "message": "moved"}
