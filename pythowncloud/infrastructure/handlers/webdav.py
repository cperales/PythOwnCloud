"""
WebDAV Server — endpoints under /dav/ for native file manager clients.
PUT calls UploadService; delete, MKCOL, MOVE and COPY call StorageService.
Authentication uses HTTP Basic Auth (via verify_basic_auth).
"""

import logging
import mimetypes
from datetime import datetime, timezone
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pythowncloud.responses import DisconnectAwareFileResponse
from starlette.requests import ClientDisconnect

from pythowncloud.auth import verify_basic_auth
from pythowncloud.helpers import declared_content_length, safe_path
from pythowncloud.infrastructure.schemas.webdav_xml import build_propfind_response
from pythowncloud.application.services import ListingService, StorageService, UploadService
from pythowncloud.domain.exceptions import (
    AlreadyExists,
    InvalidPath,
    IsAFolder,
    NotAFolder,
    NotFound,
)
from pythowncloud.infrastructure.handlers.dependencies import (
    get_listing,
    get_storage_service,
    get_upload_service,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/dav")


@router.api_route("/", methods=["OPTIONS"])
@router.api_route("/{path:path}", methods=["OPTIONS"])
async def options_handler(path: str = "", _auth: str = Depends(verify_basic_auth)):
    """OPTIONS /dav/* — return DAV capabilities."""
    return Response(
        status_code=200,
        headers={
            "Allow": "OPTIONS, GET, HEAD, PUT, DELETE, MKCOL, MOVE, COPY, PROPFIND",
            "DAV": "1, 2",
            "MS-Author-Via": "DAV",
        },
    )


async def _build_propfind_response(
    rel_path: str,
    depth_header: str,
    listing: ListingService,
) -> Response:
    """
    Helper to build PROPFIND response for a path.
    rel_path: storage-relative path (or empty for root)
    depth_header: "0" or "1"
    """
    try:
        target = await listing.get_entry(rel_path)
    except InvalidPath:
        raise HTTPException(status_code=403, detail="Path traversal denied")
    except NotFound:
        raise HTTPException(status_code=404, detail="Not found")

    # Determine the href for the target
    if rel_path:
        base_href = f"/dav/{rel_path}"
        if target.is_dir and not base_href.endswith("/"):
            base_href += "/"
    else:
        base_href = "/dav"

    # Depth 1 adds the direct children of a folder (get_entry already checked it exists)
    children = []
    if depth_header == "1" and target.is_dir:
        children = list(await listing.list_folder(target.path, must_exist=False))

    xml = build_propfind_response(
        items=children,
        base_href=base_href,
        include_self=True,
        self_item=target,
    )

    return Response(
        content=xml,
        status_code=207,
        media_type="application/xml; charset=utf-8",
    )


@router.api_route("/", methods=["PROPFIND"])
async def propfind_root(
    request: Request,
    _auth: str = Depends(verify_basic_auth),
    listing: ListingService = Depends(get_listing),
):
    """PROPFIND /dav/ (root directory)."""
    depth_header = request.headers.get("Depth", "0").strip()
    if depth_header not in ("0", "1", "infinity"):
        raise HTTPException(status_code=400, detail="Invalid Depth header")
    if depth_header == "infinity":
        raise HTTPException(status_code=403, detail="Depth: infinity not allowed")

    return await _build_propfind_response("", depth_header, listing)


@router.api_route("/{path:path}", methods=["PROPFIND"])
async def propfind_route(
    path: str,
    request: Request,
    _auth: str = Depends(verify_basic_auth),
    listing: ListingService = Depends(get_listing),
):
    """PROPFIND /dav/{path} endpoint."""
    depth_header = request.headers.get("Depth", "0").strip()
    if depth_header not in ("0", "1", "infinity"):
        raise HTTPException(status_code=400, detail="Invalid Depth header")
    if depth_header == "infinity":
        raise HTTPException(status_code=403, detail="Depth: infinity not allowed")

    return await _build_propfind_response(path, depth_header, listing)


@router.get("/")
async def get_root(_auth: str = Depends(verify_basic_auth)):
    """GET /dav/ — list root directory (return 403 to prevent browser access)."""
    raise HTTPException(status_code=403, detail="Use PROPFIND for directory listing")


@router.get("/{file_path:path}")
async def get_file(
    file_path: str,
    _auth: str = Depends(verify_basic_auth),
):
    """GET /dav/{file_path} — download a file."""
    target = safe_path(file_path)
    if not target.exists():
        raise HTTPException(status_code=404, detail="Not found")
    if target.is_dir():
        raise HTTPException(status_code=400, detail="Cannot GET a directory")

    media_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    return DisconnectAwareFileResponse(path=str(target), media_type=media_type, filename=target.name)


@router.head("/{file_path:path}")
async def head_file(
    file_path: str,
    _auth: str = Depends(verify_basic_auth),
):
    """HEAD /dav/{file_path} — get file metadata without body."""
    target = safe_path(file_path)
    if not target.exists():
        raise HTTPException(status_code=404, detail="Not found")
    if target.is_dir():
        raise HTTPException(status_code=400, detail="Cannot HEAD a directory")

    stat = target.stat()
    media_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    return Response(
        status_code=200,
        headers={
            "Content-Length": str(stat.st_size),
            "Content-Type": media_type,
            "Last-Modified": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).strftime(
                "%a, %d %b %Y %H:%M:%S GMT"
            ),
        },
    )


@router.put("/{file_path:path}")
async def upload_file(
    file_path: str,
    request: Request,
    _auth: str = Depends(verify_basic_auth),
    uploads: UploadService = Depends(get_upload_service),
):
    """PUT /dav/{file_path} — upload a file (WebDAV client sends raw binary).

    Unlike REST and S3 there is no size limit.
    """
    try:
        await uploads.check_target(file_path)
        try:
            declared = declared_content_length(request.headers)
        except ValueError:
            return Response(content="Invalid Content-Length header", status_code=400)
        # Stream to a staged file: an interrupted upload must never touch an existing file
        async with uploads.staged() as staged:
            try:
                await uploads.receive(staged, request.stream())
            except ClientDisconnect:
                logger.warning("Client disconnected during WebDAV upload of %s", file_path)
                return Response(status_code=400)

            # Verify Content-Length matches received size
            if declared is not None and staged.size != declared:
                logger.warning(
                    "WebDAV PUT Content-Length mismatch for %s: declared=%d, received=%d",
                    file_path, declared, staged.size,
                )
                return Response(
                    content=f"Expected {declared} bytes but received {staged.size} bytes",
                    status_code=400,
                )
            await uploads.store(staged, file_path)
    except InvalidPath as e:
        raise HTTPException(status_code=403, detail=str(e))
    except IsAFolder:
        raise HTTPException(status_code=400, detail="Cannot overwrite a directory")
    except NotAFolder:
        raise HTTPException(status_code=409, detail="A file is in the way of this path")
    return Response(status_code=201)


@router.delete("/{file_path:path}")
async def delete_item(
    file_path: str,
    _auth: str = Depends(verify_basic_auth),
    storage: StorageService = Depends(get_storage_service),
):
    """DELETE /dav/{file_path} — delete a file or directory."""
    try:
        await storage.delete(file_path)
    except InvalidPath as e:
        raise HTTPException(status_code=403, detail=str(e))
    except NotFound:
        raise HTTPException(status_code=404, detail="Not found")
    return Response(status_code=204)


@router.api_route("/{dir_path:path}", methods=["MKCOL"])
async def make_directory(
    dir_path: str,
    _auth: str = Depends(verify_basic_auth),
    storage: StorageService = Depends(get_storage_service),
):
    """MKCOL /dav/{dir_path} — create a directory (WebDAV spec: the parent must exist)."""
    try:
        await storage.make_folder(dir_path, parents=False)
    except InvalidPath as e:
        raise HTTPException(status_code=403, detail=str(e))
    except (NotFound, NotAFolder):
        raise HTTPException(status_code=409, detail="Parent directory does not exist")
    except AlreadyExists:
        raise HTTPException(status_code=405, detail="A file already exists at this path")
    return Response(status_code=201)


def _destination(request: Request) -> str:
    """The storage path in the Destination header (scheme, host and port stripped)."""
    destination_header = request.headers.get("Destination")
    if not destination_header:
        raise HTTPException(status_code=400, detail="Missing Destination header")
    # Example: "http://localhost:8000/dav/new/path" -> "new/path"
    dest_path = urlparse(destination_header).path
    if not dest_path.startswith("/dav/"):
        raise HTTPException(status_code=400, detail="Invalid Destination path")
    return dest_path[5:].lstrip("/")


@router.api_route("/{file_path:path}", methods=["MOVE"])
async def move_item(
    file_path: str,
    request: Request,
    _auth: str = Depends(verify_basic_auth),
    storage: StorageService = Depends(get_storage_service),
):
    """MOVE /dav/{file_path} — move/rename a file or directory (Destination header).

    With Overwrite: T (the default) an existing destination is replaced, folders too.
    """
    overwrite = request.headers.get("Overwrite", "T").upper() == "T"
    try:
        moved = await storage.move(file_path, _destination(request), overwrite=overwrite)
    except InvalidPath as e:
        raise HTTPException(status_code=403, detail=str(e))
    except NotFound:
        raise HTTPException(status_code=404, detail="Source not found")
    except AlreadyExists:
        raise HTTPException(status_code=412, detail="Destination exists (Overwrite: F)")
    return Response(status_code=204 if moved is None else 201)


@router.api_route("/{file_path:path}", methods=["COPY"])
async def copy_item(
    file_path: str,
    request: Request,
    _auth: str = Depends(verify_basic_auth),
    storage: StorageService = Depends(get_storage_service),
):
    """COPY /dav/{file_path} — copy a file or directory (Destination header).

    With Overwrite: T (the default) an existing destination is replaced, folders too.
    """
    overwrite = request.headers.get("Overwrite", "T").upper() == "T"
    try:
        await storage.copy(file_path, _destination(request), overwrite=overwrite)
    except InvalidPath as e:
        raise HTTPException(status_code=403, detail=str(e))
    except NotFound:
        raise HTTPException(status_code=404, detail="Source not found")
    except AlreadyExists:
        raise HTTPException(status_code=412, detail="Destination exists (Overwrite: F)")
    return Response(status_code=201)
