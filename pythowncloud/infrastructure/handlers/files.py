"""File API: GET, PUT, DELETE /files/*, POST /files/move, GET /health."""
import logging
import mimetypes
import os

from fastapi import APIRouter, Depends, HTTPException, Request
from pythowncloud.responses import DisconnectAwareFileResponse
from starlette.requests import ClientDisconnect

from pythowncloud.config import settings
from pythowncloud.auth import verify_api_key_or_session
from pythowncloud.models import DirectoryListing, FileInfo, MoveRequest, UploadResponse
from pythowncloud.helpers import declared_content_length, get_storage, safe_path
from pythowncloud.application.services import ListingService, StorageService, UploadService
from pythowncloud.application.validators import normalize_path
from pythowncloud.domain.exceptions import (
    AlreadyExists,
    InvalidPath,
    IsAFolder,
    NotAFolder,
    NotFound,
    StorageError,
    TooLarge,
)
from pythowncloud.infrastructure.handlers.dependencies import (
    get_listing,
    get_storage_service,
    get_upload_service,
)

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/health")
async def health(request: Request):
    storage = get_storage()
    container = request.app.state.container
    return {
        "status": "ok",
        "storage": str(storage),
        "writable": os.access(storage, os.W_OK),
        "db": container.index.available,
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
    try:
        # The folder a link really points to is the one the index knows
        rel = listing.blobs.canonical(normalize_path(file_path))
        entries = await listing.list_folder(rel)
    except NotAFolder:
        pass  # a file: download it below
    except InvalidPath as e:
        raise HTTPException(status_code=403, detail=str(e))
    except StorageError:
        raise HTTPException(status_code=404, detail="Not found")
    else:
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
        return DirectoryListing(path=rel or ".", items=items, total=len(items))
    target = safe_path(file_path)
    if not target.exists():
        raise HTTPException(status_code=404, detail="Not found")
    media_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    return DisconnectAwareFileResponse(path=str(target), media_type=media_type, filename=target.name)


@router.put("/files/{file_path:path}")
async def upload_file(
    file_path: str,
    request: Request,
    _auth: str = Depends(verify_api_key_or_session),
    uploads: UploadService = Depends(get_upload_service),
):
    try:
        await uploads.check_target(file_path)
        try:
            declared = declared_content_length(request.headers)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header")
        # Stream to a staged file: an interrupted upload must never touch an existing file
        async with uploads.staged() as staged:
            try:
                await uploads.receive(staged, request.stream(), max_bytes=settings.max_upload_bytes)
            except ClientDisconnect:
                logger.warning("Client disconnected during upload of %s", file_path)
                raise HTTPException(status_code=400, detail="Client disconnected during upload")

            # Verify Content-Length matches received size
            if declared is not None and staged.size != declared:
                logger.warning(
                    "REST PUT Content-Length mismatch for %s: declared=%d, received=%d",
                    file_path, declared, staged.size,
                )
                raise HTTPException(
                    status_code=400,
                    detail=f"Expected {declared} bytes but received {staged.size} bytes",
                )
            stored = await uploads.store(staged, file_path)
    except InvalidPath as e:
        raise HTTPException(status_code=403, detail=str(e))
    except IsAFolder:
        raise HTTPException(status_code=400, detail="Cannot overwrite a directory")
    except NotAFolder:
        raise HTTPException(status_code=409, detail="A file is in the way of this path")
    except TooLarge:
        raise HTTPException(status_code=413, detail="File exceeds maximum upload size")
    return UploadResponse(
        path=stored.path,
        size=stored.size,
        checksum=stored.checksum,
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
