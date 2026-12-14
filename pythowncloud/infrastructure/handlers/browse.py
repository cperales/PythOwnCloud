"""Browse UI routes: GET /browse/*, GET /thumb/*."""
import logging
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from pythowncloud.auth import verify_session, verify_api_key_or_session
from pythowncloud.helpers import get_storage, safe_path, _build_breadcrumbs, _parent_url
from pythowncloud.responses import DisconnectAwareFileResponse
from pythowncloud.application.services import ListingService
from pythowncloud.domain.exceptions import InvalidPath, NotAFolder, NotFound
from pythowncloud.infrastructure.handlers.dependencies import get_listing
import pythowncloud.thumbnails as thumbnails

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).parent.parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter()

FAVICON = Path(__file__).parent.parent.parent / "static" / "favicon-32.png"


@router.get("/favicon.ico", include_in_schema=False)
async def favicon():
    """Browsers request /favicon.ico by default, even without a <link rel="icon">."""
    return DisconnectAwareFileResponse(
        path=str(FAVICON),
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@router.get("/thumb/{file_path:path}", include_in_schema=False)
async def get_thumbnail(
    file_path: str,
    _auth: str = Depends(verify_api_key_or_session),
):
    """Serve a WebP thumbnail for the given file path."""
    rel_path = file_path.strip("/")

    # Path traversal protection
    safe_path(rel_path)

    # Check extension
    ext = Path(rel_path).suffix.lstrip(".").lower()
    if not thumbnails.is_thumbable(ext):
        raise HTTPException(status_code=404, detail="No thumbnail for this file type")

    thumb = await thumbnails.ensure_thumbnail(rel_path, ext)
    if thumb is None or not thumb.exists():
        raise HTTPException(status_code=404, detail="Thumbnail unavailable")

    return DisconnectAwareFileResponse(
        path=str(thumb),
        media_type="image/webp",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@router.get("/browse/", response_class=HTMLResponse, include_in_schema=False)
@router.get("/browse/{browse_path:path}", response_class=HTMLResponse, include_in_schema=False)
async def browse(
    request: Request,
    browse_path: str = "",
    _session: str = Depends(verify_session),
    listing: ListingService = Depends(get_listing),
):
    if not listing.index.available:
        raise HTTPException(status_code=503, detail="Database not configured")

    browse_path = browse_path.strip("/")
    try:
        entries = await listing.list_folder(browse_path)
    except InvalidPath:
        raise HTTPException(status_code=403, detail="Path traversal denied")
    except NotFound:
        raise HTTPException(status_code=404, detail="Directory not found")
    except NotAFolder:
        raise HTTPException(status_code=400, detail="Not a directory")

    # Exclude ignored folders such as ".thumb"
    IGNORED_FOLDERS = {".thumb"}
    items = [e for e in entries if not (e.is_dir and e.name in IGNORED_FOLDERS)]

    thumbs = {
        f.path for f in entries.files
        if thumbnails.is_thumbable(f.extension) and thumbnails.thumbnail_exists(f.path)
    }
    total_size = sum(f.size for f in entries.files)

    return templates.TemplateResponse(
        "browse.html",
        {
            "request": request,
            "show_logout": True,
            "current_path": browse_path,
            "breadcrumbs": _build_breadcrumbs(browse_path),
            "parent_url": _parent_url(browse_path),
            "items": items,
            "thumbs": thumbs,
            "total_size": total_size,
        },
    )
