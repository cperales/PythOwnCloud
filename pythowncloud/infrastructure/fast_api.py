"""The FastAPI app: middleware, error handling, static files, routes and lifespan.

``create_app(container)`` builds an app around a container; without one it uses
the server's container (SQLite + local disk + thumbnails).
"""
import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from pythowncloud.infrastructure.container import Container, default_container
from pythowncloud.infrastructure.handlers import login, files, dirs, browse, search, webdav, s3
from pythowncloud.infrastructure.schemas.s3_xml import build_error
from pythowncloud.logging_config import configure_logging
from pythowncloud.s3_auth import is_s3_request
from pythowncloud.scanner import run_and_record, run_scan

logger = logging.getLogger(__name__)
s3_logger = logging.getLogger("pythowncloud.s3")

STATIC_DIR = Path(__file__).parent.parent / "static"


class S3RequestLoggingMiddleware(BaseHTTPMiddleware):
    """Log all requests that carry S3/AWS auth headers, regardless of path."""

    async def dispatch(self, request: Request, call_next):
        is_s3 = is_s3_request(request)
        has_presigned = "X-Amz-Signature" in request.url.query

        if is_s3:
            # Log only non-sensitive amz headers (exclude credential/signature values)
            _SENSITIVE = {"x-amz-security-token"}
            amz_headers = {
                k: v for k, v in request.headers.items()
                if k.lower().startswith("x-amz-") and k.lower() not in _SENSITIVE
            }
            s3_logger.info(
                "S3 incoming: %s %s | auth=%s | amz=%s",
                request.method,
                request.url.path,
                "presigned" if has_presigned else "header",
                amz_headers,
            )

        response = await call_next(request)

        if is_s3 and response.status_code >= 400:
            s3_logger.warning(
                "S3 error response: %s %s → %d  (S3 API is at /storage/...)",
                request.method, request.url.path, response.status_code,
            )

        return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    container = app.state.container
    await container.startup()
    # Listeners may reopen the same container: a scan from the previous run is over.
    container.coordination.scan.reset()
    # Listings cached against another database (an earlier app in the same process) are stale
    container.listing_cache.clear()

    scan_task: asyncio.Task | None = None
    if await container.index.is_empty():
        logger.info("Fresh database detected — triggering initial scan")
        # Started and recorded like a scan asked for over the API; with several
        # workers only the one that gets the scan lock runs it
        if container.coordination.scan.try_start():
            scan_task = asyncio.create_task(run_and_record(container, run_scan))

    try:
        yield
    finally:
        if scan_task is not None:
            scan_task.cancel()
            with suppress(asyncio.CancelledError):
                await scan_task
        await container.shutdown()


def create_app(container: Container | None = None) -> FastAPI:
    """Build the app around container (the server's by default).

    An in-memory app serves listing, upload, delete, move, copy, search and
    login. It does not serve file contents: downloads still read
    ``settings.storage_path`` through ``safe_path``, and auth reads ``settings``.
    """
    app = FastAPI(
        title="PythOwnCloud",
        version="0.2.0",
        description="Lightweight self-hosted cloud storage API",
        lifespan=lifespan,
    )

    app.state.container = container if container is not None else default_container

    app.add_middleware(S3RequestLoggingMiddleware)

    @app.exception_handler(404)
    async def not_found_handler(request: Request, _exc):
        """Return S3 XML errors for S3-authenticated requests that hit unknown paths."""
        if is_s3_request(request):
            s3_logger.warning(
                "S3 404: %s %s — endpoint must include /storage/ (configure as http://host:8000/)",
                request.method, request.url.path,
            )
            return Response(
                content=build_error("NoSuchKey", "The specified key does not exist", request.url.path),
                media_type="application/xml",
                status_code=404,
            )
        return JSONResponse(status_code=404, content={"detail": "Not Found"})

    @app.exception_handler(405)
    async def method_not_allowed_handler(request: Request, exc):
        """Return S3 XML errors for S3-authenticated requests with an unsupported method."""
        headers = getattr(exc, "headers", None)
        if is_s3_request(request):
            s3_logger.warning("S3 405: %s %s", request.method, request.url.path)
            return Response(
                content=build_error(
                    "MethodNotAllowed",
                    "The specified method is not allowed against this resource.",
                    request.url.path,
                ),
                media_type="application/xml",
                status_code=405,
                headers=headers,
            )
        return JSONResponse(status_code=405, content={"detail": "Method Not Allowed"}, headers=headers)

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    app.include_router(login.router)
    app.include_router(files.router)
    app.include_router(dirs.router)
    app.include_router(browse.router)
    app.include_router(search.router)
    app.include_router(webdav.router)
    app.include_router(s3.router)  # S3-compatible API at /storage/ (no prefix)
    return app


def create_server_app() -> FastAPI:
    """The server, with its logging set up: what ``uvicorn --factory`` is given.

    ``create_app`` leaves logging alone, as an app built into something else should.
    """
    configure_logging()
    return create_app()
