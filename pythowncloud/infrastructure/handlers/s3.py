"""
S3-compatible API router — endpoints under /storage/ (single hardcoded bucket).

Implements AWS Signature V4 auth and a subset of S3 operations:
- Single-object: GET, PUT, HEAD, DELETE
- Bucket operations: ListBuckets, CreateBucket, HeadBucket, ListObjects (V1 and V2),
  DeleteBucket (always refused: the bucket is the storage root), DeleteObjects
- Multipart upload: CreateMultipartUpload, UploadPart, CompleteMultipartUpload, AbortMultipartUpload

PutObject and UploadPart bodies sent with aws-chunked framing (x-amz-content-sha256:
STREAMING-*, the aws CLI v2 default) are decoded by s3_chunked while they stream.
"""

import asyncio
import base64
import binascii
import hashlib
import logging
import urllib.parse
import xml.etree.ElementTree as ET
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timezone
from typing import AsyncIterable

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from starlette.requests import ClientDisconnect

from pythowncloud.auth import verify_basic_auth
from pythowncloud.application.services import MultipartService, StorageService, UploadService
from pythowncloud.domain.entities import StoredFile
from pythowncloud.domain.exceptions import (
    AlreadyExists,
    InvalidPath,
    InvalidUploadPart,
    IsAFolder,
    NoSuchUpload,
    NotAFolder,
    NotFound,
    RootNotAllowed,
    StorageError,
    TooLarge,
)
from pythowncloud.infrastructure.handlers.dependencies import (
    get_listing,
    get_multipart_service,
    get_upload_service,
)
from pythowncloud.config import settings
from pythowncloud.helpers import declared_content_length, safe_path
from pythowncloud.responses import DisconnectAwareFileResponse
from pythowncloud.s3_auth import verify_s3_auth
from pythowncloud.s3_chunked import (
    CHUNKED,
    UNSUPPORTED,
    AwsChunkedDecoder,
    ChunkedBodyError,
    announced_trailers,
    chunked_mode,
)
from pythowncloud.infrastructure.schemas.s3_xml import (
    build_abort_multipart,
    build_complete_multipart,
    build_copy_object,
    build_error,
    build_delete_result,
    build_error_with_details,
    build_initiate_multipart,
    build_list_buckets,
    build_list_objects_v2,
    build_list_parts,
    parse_delete_objects,
    placeholder_etag,
)

logger = logging.getLogger(__name__)

router = APIRouter()


class UploadBusy(Exception):
    """No upload slot became free within s3_upload_queue_timeout_seconds."""


@asynccontextmanager
async def _upload_slot(slots):
    """Hold one upload slot; raise UploadBusy if none frees up in time.

    The slots (container.coordination.upload_slots, s3_max_concurrent_uploads of
    them, shared by every worker) cap parallel upload streams (PutObject +
    UploadPart) so bulk syncs don't starve reads on a Pi 3, where Ethernet and
    the USB disk share one USB 2.0 bus.
    """
    async with AsyncExitStack() as stack:
        try:
            await stack.enter_async_context(slots.slot(settings.s3_upload_queue_timeout_seconds))
        except (TimeoutError, asyncio.TimeoutError):
            raise UploadBusy() from None
        yield


def _slots(request: Request):
    return request.app.state.container.coordination.upload_slots


def _slow_down_response(key: str) -> Response:
    """503 SlowDown — S3 clients (AWS SDK, rclone) back off and retry."""
    return Response(
        content=build_error("SlowDown", "Too many concurrent uploads, retry shortly", key=key),
        media_type="application/xml",
        status_code=503,
        headers={"Retry-After": "5"},
    )


def _has_real_sha256(request: Request) -> bool:
    """True when x-amz-content-sha256 carries a real payload digest.

    UNSIGNED-PAYLOAD and STREAMING-* (aws-chunked) values are not digests of the body.
    """
    sha_header = request.headers.get("x-amz-content-sha256", "")
    return bool(sha_header) and not sha_header.startswith(("UNSIGNED-PAYLOAD", "STREAMING-"))


def _verify_payload(
    request: Request,
    size: int,
    sha256_hex: str | None,
    md5_hex: str,
    key: str,
    *,
    decoder: AwsChunkedDecoder | None = None,
) -> tuple[str, str] | None:
    """Verify the received body against declared metadata.

    Returns an (S3 error code, message) pair if verification fails, or None on success.
    size, sha256_hex and md5_hex describe the stored bytes (decoded, for an
    aws-chunked body: pass its decoder). Checks:
    - Content-Length vs bytes received (the framed size for aws-chunked)
    - x-amz-decoded-content-length vs size (aws-chunked only)
    - x-amz-content-sha256 (real digests only, not UNSIGNED-PAYLOAD/STREAMING-*);
      requires sha256_hex to have been computed (see _has_real_sha256)
    - Content-MD5 (when present)
    - aws-chunked trailer checksums
    """
    # 1. Content-Length check
    try:
        declared = declared_content_length(request.headers)
    except ValueError:
        logger.warning("Invalid Content-Length header for %s: %r", key, request.headers.get("content-length"))
        return "InvalidArgument", "Invalid Content-Length header"
    received = decoder.raw_size if decoder else size
    if declared is not None and received != declared:
        logger.warning(
            "Content-Length mismatch for %s: declared=%d, received=%d",
            key, declared, received,
        )
        return "IncompleteBody", f"Expected {declared} bytes but received {received} bytes"

    # 1b. Decoded length of an aws-chunked body
    if decoder:
        decoded = request.headers.get("x-amz-decoded-content-length")
        if decoded is not None:
            if not decoded.strip().isdigit():
                logger.warning("Invalid x-amz-decoded-content-length for %s: %r", key, decoded)
                return "InvalidArgument", "Invalid x-amz-decoded-content-length header"
            if size != int(decoded):
                logger.warning(
                    "Decoded length mismatch for %s: declared=%s, received=%d",
                    key, decoded.strip(), size,
                )
                return "IncompleteBody", f"Expected {int(decoded)} bytes but received {size} bytes"

    # 2. x-amz-content-sha256 check (only real digests)
    if _has_real_sha256(request):
        sha_header = request.headers["x-amz-content-sha256"].lower()
        if sha256_hex is None:
            # Caller did not hash the body: a programming error, never trust the payload
            logger.error("SHA-256 not computed for %s despite a real x-amz-content-sha256", key)
            return "InternalError", "Payload SHA-256 was not computed"
        if sha256_hex != sha_header:
            logger.warning(
                "SHA-256 mismatch for %s: declared=%s, computed=%s",
                key, sha_header, sha256_hex,
            )
            return "XAmzContentSHA256Mismatch", "The provided 'x-amz-content-sha256' header does not match what was computed."

    # 3. Content-MD5 check
    md5_header = request.headers.get("content-md5")
    if md5_header:
        try:
            expected = base64.b64decode(md5_header, validate=True)
        except (binascii.Error, ValueError):
            expected = b""
        if len(expected) != 16:
            logger.warning("Invalid Content-MD5 header for %s: %r", key, md5_header)
            return "InvalidDigest", "The Content-MD5 you specified was invalid."
        if md5_hex != expected.hex():
            logger.warning(
                "MD5 mismatch for %s: declared=%s, computed=%s",
                key, expected.hex(), md5_hex,
            )
            return "BadDigest", "The Content-MD5 you specified did not match what we received."

    # 4. Trailer checksums (aws-chunked)
    if decoder:
        return decoder.checksum_error(sha256_hex)

    return None


def _request_body(request: Request) -> tuple[AsyncIterable[bytes], AwsChunkedDecoder | None]:
    """The upload body to receive, with any aws-chunked framing removed (issue #46).

    Call only when chunked_mode is not UNSUPPORTED.
    """
    if chunked_mode(request.headers) == CHUNKED:
        decoder = AwsChunkedDecoder(request.stream(), announced=announced_trailers(request.headers))
        return decoder.chunks(), decoder
    return request.stream(), None


def _not_implemented_response(request: Request, key: str) -> Response:
    """501 for an aws-chunked variant we can't decode (rather than store it framed)."""
    payload = request.headers.get("x-amz-content-sha256", "")
    logger.warning("Refused S3 upload of %s: unsupported x-amz-content-sha256 %s", key, payload)
    return Response(
        content=build_error("NotImplemented", f"x-amz-content-sha256 {payload} is not supported", key=key),
        media_type="application/xml",
        status_code=501,
    )


def _verification_failed_response(error: tuple[str, str], key: str) -> Response:
    """S3 XML error response for a failed _verify_payload check."""
    code, message = error
    return Response(
        content=build_error(code, message, key=key),
        media_type="application/xml",
        status_code=500 if code == "InternalError" else 400,
    )


# ─── List Buckets ──────────────────────────────────────────────────────────

def list_buckets_response() -> Response:
    """ListBuckets XML response (single hardcoded bucket 'storage')."""
    return Response(
        content=build_list_buckets(settings.s3_access_key),
        media_type="application/xml",
        status_code=200,
    )


# ─── Bucket Operations ────────────────────────────────────────────────────

@router.put("/storage")
async def create_bucket(request: Request, _auth: str = Depends(verify_s3_auth)):
    """PUT /storage — CreateBucket. The single bucket always exists, so this is idempotent."""
    # Drain the optional <CreateBucketConfiguration> body (LocationConstraint); it is ignored.
    async for _ in request.stream():
        pass
    return Response(status_code=200, headers={"Location": "/storage"})


@router.head("/storage")
async def head_bucket(_auth: str = Depends(verify_s3_auth)):
    """HEAD /storage — HeadBucket (return 200 if bucket exists)."""
    return Response(status_code=200)


@router.get("/storage")
async def get_bucket(request: Request, _auth: str = Depends(verify_s3_auth)):
    """GET /storage — ListObjects V1/V2 or GetBucketVersioning."""
    # Handle ?versioning query (return empty/disabled versioning config)
    if "versioning" in request.query_params:
        return Response(
            content='<?xml version="1.0" encoding="UTF-8"?>'
            '<VersioningConfiguration xmlns="http://s3.amazonaws.com/doc/2006-03-01/"/>',
            media_type="application/xml",
        )
    return await _list_objects_v2(request)


@router.delete("/storage")
async def delete_bucket(request: Request, _auth: str = Depends(verify_s3_auth)):
    """DELETE /storage — DeleteBucket. The bucket is the storage root: always refused."""
    async for _ in request.stream():
        pass
    try:
        has_files = bool(await get_listing(request).list_files_under("", limit=1))
    except Exception as e:
        logger.error("S3 DeleteBucket error: %s", e, exc_info=True)
        return Response(
            content=build_error("InternalError", "Failed to check the bucket"),
            media_type="application/xml",
            status_code=500,
        )
    if has_files:
        return Response(
            content=build_error("BucketNotEmpty", "The bucket you tried to delete is not empty"),
            media_type="application/xml",
            status_code=409,
        )
    return Response(
        content=build_error("AccessDenied", "The storage bucket cannot be deleted"),
        media_type="application/xml",
        status_code=403,
    )


@router.post("/storage")
async def post_bucket(request: Request, _auth: str = Depends(verify_s3_auth)):
    """POST /storage?delete — DeleteObjects."""
    if "delete" in request.query_params:
        return await _delete_objects(request, _storage_service(request))
    return Response(
        content=build_error("InvalidArgument", "Invalid POST parameters"),
        media_type="application/xml",
        status_code=400,
    )


# Plenty for 1000 keys of up to 1024 bytes each, with their XML around them
_DELETE_OBJECTS_MAX_BODY = 2 * 1024 * 1024
_DELETE_OBJECTS_MAX_KEYS = 1000


def _malformed_xml_response(message: str) -> Response:
    return Response(
        content=build_error("MalformedXML", message),
        media_type="application/xml",
        status_code=400,
    )


async def _delete_objects(request: Request, storage: StorageService) -> Response:
    """POST ?delete — delete up to 1000 keys listed in a <Delete> body.

    Each key is deleted like DeleteObject: a missing key is reported as
    deleted (as S3 does), and a folder key removes the folder. Then the
    folders left empty are removed, once for the whole request.
    """
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > _DELETE_OBJECTS_MAX_BODY:
            return _malformed_xml_response("The request body is too large")

    sha256 = hashlib.sha256(body).hexdigest() if _has_real_sha256(request) else None
    error = _verify_payload(request, len(body), sha256, hashlib.md5(body).hexdigest(), key="")
    if error:
        return _verification_failed_response(error, key="")

    try:
        keys, quiet = parse_delete_objects(bytes(body))
    except ValueError as e:
        logger.warning("Failed to parse DeleteObjects XML: %s", e)
        return _malformed_xml_response("The XML you provided was not well-formed")
    if not keys:
        return _malformed_xml_response("At least one object must be listed")
    if len(keys) > _DELETE_OBJECTS_MAX_KEYS:
        return _malformed_xml_response(f"At most {_DELETE_OBJECTS_MAX_KEYS} objects can be deleted at once")

    deleted: list[str] = []
    errors: list[tuple[str, str, str]] = []
    for key in keys:
        try:
            await storage.delete(key, missing_ok=True)
        except RootNotAllowed:
            errors.append((key, "InvalidArgument", "Cannot delete the bucket root"))
        except InvalidPath:
            errors.append((key, "AccessDenied", "Access Denied"))
        except Exception as e:
            logger.error("S3 DeleteObjects error for %s: %s", key, e, exc_info=True)
            errors.append((key, "InternalError", "Failed to delete the object"))
        else:
            deleted.append(key)
    # S3 has no folders: those left empty go too
    await storage.prune_empty_parents(deleted)

    logger.info("S3 DeleteObjects: %d deleted, %d errors", len(deleted), len(errors))
    return Response(
        content=build_delete_result(deleted, errors, quiet),
        media_type="application/xml",
        status_code=200,
    )


# ─── Single-Object Operations ──────────────────────────────────────────────

@router.put("/storage/{key:path}")
async def put_object(key: str, request: Request, _auth: str = Depends(verify_s3_auth)):
    """
    PUT /storage/{key} — Upload a file (single request or as part of multipart).

    Handles:
    - Simple PUT (no partNumber): single-file upload
    - PUT with partNumber + uploadId: multipart part upload
    - PUT with trailing slash: create empty directory
    """
    # PUT /storage/ (empty key) is a CreateBucket call with a trailing slash —
    # treat it as the bucket operation instead of trying to open the root dir.
    if not key:
        return Response(status_code=200, headers={"Location": "/storage"})

    # CopyObject (x-amz-copy-source header present)
    if request.headers.get("x-amz-copy-source"):
        return await _copy_object(key, request, _storage_service(request))

    # Check for multipart parameters
    part_number_str = request.query_params.get("partNumber")
    upload_id = request.query_params.get("uploadId")

    # Multipart part upload
    if part_number_str and upload_id:
        if not (part_number_str.isdecimal() and 1 <= int(part_number_str) <= 10000):
            return Response(
                content=build_error("InvalidArgument", "partNumber must be between 1 and 10000", key),
                media_type="application/xml",
                status_code=400,
            )
        return await _upload_part(
            key, upload_id, int(part_number_str), request,
            get_upload_service(request), get_multipart_service(request),
        )

    # Simple PUT: single-file upload
    now = datetime.now(timezone.utc)
    content_sha256 = request.headers.get("x-amz-content-sha256", "(none)")
    logger.info("S3 PUT received [%02d:%02d:%02d]: key=%s, content-length=%s, decoded-content-length=%s, content-sha256=%s",
                now.hour, now.minute, now.second, key, request.headers.get("content-length"),
                request.headers.get("x-amz-decoded-content-length"), content_sha256)
    try:
        # A directory marker (trailing slash) creates an empty folder
        if key.endswith("/"):
            try:
                await _storage_service(request).make_folder(key, parents=True)
            except InvalidPath:
                return Response(status_code=403)
            except (AlreadyExists, NotAFolder):
                return Response(
                    content=build_error("InvalidRequest", "A file is in the way of this folder", key),
                    status_code=409,
                    media_type="application/xml",
                )
            return Response(status_code=200, headers={"ETag": '""'})

        return await _put_file(key, request, get_upload_service(request))

    except HTTPException as e:
        return Response(
            content=build_error("AccessDenied", str(e.detail), key=key),
            media_type="application/xml",
            status_code=e.status_code,
        )
    except Exception as e:
        logger.error("S3 PUT error: %s", e, exc_info=True)
        return Response(
            content=build_error("InternalError", "Failed to upload file"),
            media_type="application/xml",
            status_code=500,
        )


async def _put_file(key: str, request: Request, uploads: UploadService) -> Response:
    """A single-request PutObject of a file."""
    if chunked_mode(request.headers) == UNSUPPORTED:
        return _not_implemented_response(request, key)
    try:
        # Only a directory marker may name the root; a file upload must not replace it
        await uploads.check_target(key)
        body, decoder = _request_body(request)
        # Stream to a staged file: an interrupted upload must never touch an existing object
        async with uploads.staged() as staged:
            async with _upload_slot(_slots(request)):
                await uploads.receive(staged, body, max_bytes=settings.max_upload_bytes)

            # Verify the received body against declared metadata
            error = _verify_payload(request, staged.size, staged.sha256, staged.md5, key, decoder=decoder)
            if error:
                return _verification_failed_response(error, key)

            # Size of the object being overwritten, captured before the replace
            previous_size = (await uploads.check_target(key)).replaces if staged.size == 0 else None
            stored = await uploads.store(staged, key)
    except UploadBusy:
        return _slow_down_response(key)
    except ChunkedBodyError as e:
        logger.warning("Malformed aws-chunked body for %s: %s", key, e.message)
        return _verification_failed_response((e.code, e.message), key)
    except ClientDisconnect:
        logger.warning("Client disconnected during S3 PUT for %s (content-sha256=%s)", key, request.headers.get("x-amz-content-sha256"))
        return Response(
            content=build_error("ServiceUnavailable", "Client disconnected during upload", key=key),
            media_type="application/xml",
            status_code=503,
        )
    except (InvalidPath, IsAFolder, NotAFolder, TooLarge) as e:
        return _upload_error_response(e, key)

    # Log when a non-empty object is replaced with 0 bytes (valid S3, but rare)
    if previous_size:
        logger.warning(
            "S3 PUT replaced %s (%d bytes) with 0-byte object (content-length=%s)",
            key, previous_size, request.headers.get("content-length"),
        )
    # Return success with MD5 as ETag
    return Response(status_code=200, headers={"ETag": f'"{stored.md5}"'})


def _upload_error_response(error: StorageError, key: str) -> Response:
    """The S3 XML error for a refused upload."""
    if isinstance(error, InvalidPath):
        code, message, status = "AccessDenied", str(error), 403
    elif isinstance(error, IsAFolder):
        code, message, status = "InvalidRequest", "A folder cannot be replaced by an object", 400
    elif isinstance(error, NotAFolder):
        code, message, status = "InvalidRequest", "A file is in the way of this folder", 409
    else:
        code, message, status = "EntityTooLarge", "Your proposed upload exceeds the maximum allowed size", 400
    return Response(
        content=build_error(code, message, key=key),
        media_type="application/xml",
        status_code=status,
    )


async def _copy_object(dst_key: str, request: Request, storage: StorageService) -> Response:
    """Handle CopyObject: PUT with x-amz-copy-source header."""
    copy_source = urllib.parse.unquote(request.headers["x-amz-copy-source"])
    src_key = copy_source.lstrip("/")
    if src_key.startswith("storage/"):
        src_key = src_key[len("storage/"):]

    # rclone keeps the source's modification time in x-amz-meta-mtime (Unix seconds)
    mtime_raw = request.headers.get("x-amz-meta-mtime")
    modified_at = datetime.fromtimestamp(float(mtime_raw), tz=timezone.utc) if mtime_raw else None

    try:
        copied = await storage.copy(
            src_key, dst_key, overwrite=True, only="file", modified_at=modified_at,
            replace_folders=False,  # an object key must never wipe a folder
        )
    except NotFound:
        return Response(
            content=build_error("NoSuchKey", "The source key does not exist", src_key),
            status_code=404,
            media_type="application/xml",
        )
    except IsAFolder as e:
        return Response(
            content=build_error("InvalidRequest", "A folder cannot be copied or replaced", e.path),
            status_code=400,
            media_type="application/xml",
        )
    except InvalidPath:
        return Response(status_code=403)

    logger.info(
        "S3 CopyObject: %s -> %s (mtime=%s)", src_key, dst_key, mtime_raw,
    )

    return Response(
        content=build_copy_object(copied.md5, copied.modified_at),
        status_code=200,
        media_type="application/xml",
    )


async def _object_etag(request: Request, key: str) -> str:
    """The ETag GetObject and HeadObject send: the indexed MD5, as ListObjects reports it.

    Clients compare a 32-hex ETag with the MD5 of what they download. When the
    index has no MD5 for the file as it is now (changed on disk since the last
    scan), send the placeholder ListObjects uses for files without one.
    """
    container = request.app.state.container
    path = container.blobs.canonical(key.lstrip("/"))
    stat = await container.blobs.stat(path)
    try:
        entry = await container.index.get(path)
    except Exception:
        logger.warning("Index lookup of %s failed", path, exc_info=True)
        entry = None
    if isinstance(entry, StoredFile) and entry.md5 and entry.describes(stat.size, stat.modified_at):
        return f'"{entry.md5}"'
    return f'"{placeholder_etag(stat.size, stat.modified_at)}"'


@router.get("/storage/{key:path}")
async def get_object(key: str, request: Request, _auth: str = Depends(verify_s3_auth)):
    """
    GET /storage/{key} — Download a file or list parts.
    GET /storage/{key}?uploadId=X — ListParts for multipart upload.
    """
    try:
        # Check for multipart list-parts first
        upload_id = request.query_params.get("uploadId")
        if upload_id:
            return await _list_parts(key, upload_id, get_multipart_service(request))

        # Check if this is bucket listing (no key or empty key)
        if not key or key == "":
            return await _list_objects_v2(request)

        target = safe_path(key)
        if not target.exists():
            return Response(
                content=build_error("NoSuchKey", "The specified key does not exist.", key=key),
                media_type="application/xml",
                status_code=404,
            )
        if target.is_dir():
            return Response(
                content=build_error("InvalidArgument", "Key is a directory"),
                media_type="application/xml",
                status_code=400,
            )
        return DisconnectAwareFileResponse(target, headers={"ETag": await _object_etag(request, key)})
    except HTTPException as e:
        return Response(
            content=build_error("AccessDenied", str(e.detail), key=key),
            media_type="application/xml",
            status_code=e.status_code,
        )
    except Exception as e:
        logger.error("S3 GET error: %s", e, exc_info=True)
        return Response(
            content=build_error("InternalError", "Failed to download file"),
            media_type="application/xml",
            status_code=500,
        )


@router.head("/storage/{key:path}")
async def head_object(key: str, request: Request, _auth: str = Depends(verify_s3_auth)):
    """HEAD /storage/{key} — Get file metadata."""
    try:
        target = safe_path(key)
        if not target.exists():
            return Response(status_code=404)
        if target.is_dir():
            return Response(status_code=404)

        stat = target.stat()
        return Response(
            status_code=200,
            headers={
                "ETag": await _object_etag(request, key),
                "Content-Length": str(stat.st_size),
                "Last-Modified": datetime.fromtimestamp(
                    stat.st_mtime, tz=timezone.utc
                ).strftime("%a, %d %b %Y %H:%M:%S GMT"),
            },
        )
    except HTTPException:
        return Response(status_code=403)
    except Exception as e:
        logger.error("S3 HEAD error: %s", e, exc_info=True)
        return Response(status_code=500)


@router.delete("/storage/{key:path}")
async def delete_object(key: str, request: Request, _auth: str = Depends(verify_s3_auth)):
    """
    DELETE /storage/{key} — Delete a file or abort multipart upload.

    Handles:
    - DELETE without uploadId: delete file
    - DELETE with uploadId: abort multipart upload
    """
    upload_id = request.query_params.get("uploadId")

    if upload_id:
        # Abort multipart upload
        return await _abort_multipart(upload_id, get_multipart_service(request))

    # Delete a file, or a folder with everything in it. S3 returns 204 even when
    # nothing is there, and a stale index row goes too. S3 has no folders, so
    # the folders above it that are left empty go as well (issue #47).
    storage = _storage_service(request)
    try:
        await storage.delete(key, missing_ok=True)
    except RootNotAllowed:
        return Response(
            content=build_error("InvalidArgument", "Cannot delete the bucket root", key),
            status_code=400,
            media_type="application/xml",
        )
    except InvalidPath:
        return Response(status_code=403)
    except Exception as e:
        logger.error("S3 DELETE error: %s", e, exc_info=True)
        return Response(status_code=500)
    await storage.prune_empty_parents([key])
    return Response(status_code=204)


# ─── Multipart Upload ──────────────────────────────────────────────────────

@router.post("/storage/{key:path}")
async def post_object(key: str, request: Request, _auth: str = Depends(verify_s3_auth)):
    """
    POST /storage/{key} — Initiate or complete multipart upload.

    Handles:
    - POST with ?uploads: InitiateMultipartUpload
    - POST with ?uploadId=X: CompleteMultipartUpload
    - GET with ?uploadId=X: ListParts (handled by separate route)
    """
    uploads_param = request.query_params.get("uploads")
    upload_id = request.query_params.get("uploadId")

    # POST /storage/?delete is DeleteObjects with a trailing slash
    if not key and "delete" in request.query_params:
        return await _delete_objects(request, _storage_service(request))

    if uploads_param == "":
        # InitiateMultipartUpload
        return await _initiate_multipart(key, get_multipart_service(request))
    elif upload_id:
        # CompleteMultipartUpload
        return await _complete_multipart(key, upload_id, request, get_multipart_service(request))
    else:
        return Response(
            content=build_error("InvalidArgument", "Invalid POST parameters"),
            media_type="application/xml",
            status_code=400,
        )


# ─── Multipart Helper Functions ────────────────────────────────────────────

def _no_such_upload_response() -> Response:
    return Response(
        content=build_error("NoSuchUpload", "The specified upload does not exist."),
        media_type="application/xml",
        status_code=404,
    )


async def _initiate_multipart(key: str, multipart: MultipartService) -> Response:
    """POST ?uploads — create a new multipart upload."""
    try:
        upload_id = await multipart.initiate(key)

        logger.info(f"Initiated multipart upload {upload_id} for {key}")

        return Response(
            content=build_initiate_multipart("storage", key, upload_id),
            media_type="application/xml",
            status_code=200,
        )
    except Exception as e:
        logger.error("Multipart init error: %s", e, exc_info=True)
        return Response(
            content=build_error("InternalError", "Failed to initiate multipart upload"),
            media_type="application/xml",
            status_code=500,
        )


async def _upload_part(
    key: str,
    upload_id: str,
    part_number: int,
    request: Request,
    uploads: UploadService,
    multipart: MultipartService,
) -> Response:
    """PUT ?partNumber=N&uploadId=X — upload a part."""
    content_sha256 = request.headers.get("x-amz-content-sha256", "(none)")
    logger.info("S3 part upload: part_number=%d, upload_id=%s, content-sha256=%s", part_number, upload_id, content_sha256)
    if chunked_mode(request.headers) == UNSUPPORTED:
        return _not_implemented_response(request, key)
    try:
        await multipart.parts(upload_id)  # refuse an unknown upload before reading the body

        body, decoder = _request_body(request)
        # Only pay for SHA-256 (costly on the Pi 3 CPU) when the client sent a real digest
        sha256 = _has_real_sha256(request) or bool(decoder and decoder.wants_sha256)
        try:
            async with uploads.staged(sha256=sha256) as staged:
                async with _upload_slot(_slots(request)):
                    await uploads.receive(staged, body, max_bytes=settings.max_upload_bytes)

                # Verify the received part against declared metadata
                error = _verify_payload(request, staged.size, staged.sha256, staged.md5, key, decoder=decoder)
                if error:
                    return _verification_failed_response(error, key)
                await multipart.save_part(upload_id, part_number, staged)
        except UploadBusy:
            return _slow_down_response(key)
        except TooLarge as e:
            return _upload_error_response(e, key)
        except ChunkedBodyError as e:
            logger.warning("Malformed aws-chunked part body for %s: %s", upload_id, e.message)
            return _verification_failed_response((e.code, e.message), key)
        except ClientDisconnect:
            logger.warning("Client disconnected during S3 part upload for %s (content-sha256=%s)", upload_id, request.headers.get("x-amz-content-sha256"))
            return Response(
                content=build_error("ServiceUnavailable", "Client disconnected during part upload", key=key),
                media_type="application/xml",
                status_code=503,
            )

        logger.info(f"Uploaded part {part_number} for {upload_id} ({staged.size} bytes)")

        return Response(
            status_code=200,
            headers={"ETag": f'"{staged.md5}"'},
        )
    except NoSuchUpload:
        return _no_such_upload_response()
    except Exception as e:
        logger.error("Part upload error: %s", e, exc_info=True)
        return Response(
            content=build_error("InternalError", "Failed to upload part"),
            media_type="application/xml",
            status_code=500,
        )


def _invalid_part_response(error: InvalidUploadPart, key: str) -> Response:
    number = error.number
    extra = None
    if error.reason == "empty":
        code, message = "MalformedXML", "At least one part must be listed"
    elif error.reason == "missing":
        code, message = "InvalidPartOrder", f"Part {number} not found"
    elif error.reason == "etag":
        code, message = "InvalidPartOrder", f"ETag mismatch for part {number}"
    elif error.reason == "file_missing":
        code, message = "InvalidPart", f"Part {number} file not found"
        extra = {"PartNumber": str(number)}
    elif error.reason == "size":
        code, message = "InvalidPart", f"Part {number} size mismatch: recorded {error.expected}, actual {error.actual}"
        extra = {"PartNumber": str(number), "ActualSize": str(error.actual)}
    else:
        code, message = "InvalidPart", f"Assembled size mismatch: expected {error.expected}, got {error.actual}"
        extra = {"PartNumber": "0", "ActualSize": str(error.actual)}
    logger.warning("CompleteMultipartUpload refused for %s: %s", key, message)
    content = (
        build_error_with_details(code, message, key=key, extra=extra)
        if extra else build_error(code, message, key=key)
    )
    return Response(content=content, media_type="application/xml", status_code=400)


async def _complete_multipart(
    key: str, upload_id: str, request: Request, multipart: MultipartService
) -> Response:
    """POST ?uploadId=X — complete the multipart upload."""
    try:
        await multipart.parts(upload_id)  # NoSuchUpload comes before a bad body

        # Parse CompleteMultipartUpload XML from request body
        body = await request.body()
        logger.warning("CompleteMultipartUpload body (%d bytes): %r", len(body), body[:500] if body else b"")
        try:
            root = ET.fromstring(body)
            parts_from_request = {}

            # Try with S3 namespace first, then fallback to no namespace
            NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"
            parts_elems = root.findall(f".//{NS}Part")
            if not parts_elems:
                parts_elems = root.findall(".//Part")


            for part_elem in parts_elems:
                # Try namespace-qualified first, then fallback
                pn_text = part_elem.findtext(f"{NS}PartNumber") or part_elem.findtext("PartNumber")
                etag_text = part_elem.findtext(f"{NS}ETag") or part_elem.findtext("ETag")
                if not (pn_text and etag_text):
                    # Skipping it would join the other parts and drop this one's data
                    return Response(
                        content=build_error("MalformedXML", "Each part needs a PartNumber and an ETag"),
                        media_type="application/xml",
                        status_code=400,
                    )
                parts_from_request[int(pn_text)] = etag_text
        except Exception as e:
            logger.warning("Failed to parse CompleteMultipartUpload XML: %s", e)
            return Response(
                content=build_error("InvalidArgument", "Invalid request body"),
                media_type="application/xml",
                status_code=400,
            )

        stored = await multipart.complete(upload_id, key, parts_from_request)

        logger.info(f"Completed multipart upload {upload_id} to {key}")

        return Response(
            content=build_complete_multipart("storage", key, f'"{stored.md5}"', location=f"/storage/{key}"),
            media_type="application/xml",
            status_code=200,
        )
    except NoSuchUpload:
        return _no_such_upload_response()
    except InvalidUploadPart as e:
        return _invalid_part_response(e, key)
    except (InvalidPath, IsAFolder, NotAFolder) as e:
        return _upload_error_response(e, key)
    except Exception as e:
        logger.error("Multipart complete error: %s", e, exc_info=True)
        return Response(
            content=build_error("InternalError", "Failed to complete multipart upload"),
            media_type="application/xml",
            status_code=500,
        )


async def _abort_multipart(upload_id: str, multipart: MultipartService) -> Response:
    """DELETE ?uploadId=X — abort the multipart upload."""
    try:
        await multipart.abort(upload_id)  # S3 returns 204 even if not found
        logger.info(f"Multipart abort requested for {upload_id}")
        return Response(status_code=204)
    except Exception as e:
        logger.error("Multipart abort error: %s", e, exc_info=True)
        return Response(status_code=500)


async def _list_parts(key: str, upload_id: str, multipart: MultipartService) -> Response:
    """GET ?uploadId=X — list all parts of a multipart upload."""
    try:
        try:
            uploaded = await multipart.parts(upload_id)
        except NoSuchUpload:
            return _no_such_upload_response()

        # Build parts list
        parts = []
        for number, part in sorted(uploaded.items()):
            parts.append({
                "part_number": number,
                "size": part.size,
                "etag": f'"{part.md5}"',
                "modified_at": datetime.now(tz=timezone.utc),
            })

        return Response(
            content=build_list_parts("storage", key, upload_id, parts),
            media_type="application/xml",
            status_code=200,
        )
    except Exception as e:
        logger.error("List parts error: %s", e, exc_info=True)
        return Response(
            content=build_error("InternalError", "Failed to list parts"),
            media_type="application/xml",
            status_code=500,
        )


def _storage_service(request: Request) -> StorageService:
    """The app's StorageService."""
    return request.app.state.container.storage


def _continuation_token(key: str) -> str:
    """Encode the last key of a page as a keyset cursor."""
    return base64.urlsafe_b64encode(key.encode()).decode().rstrip("=")


async def _list_objects_v2(request: Request) -> Response:
    """GET /storage?list-type=2[&prefix=...&delimiter=...] — list objects."""
    try:
        raw_prefix = request.query_params.get("prefix", "")
        delimiter = request.query_params.get("delimiter", "")
        max_keys = int(request.query_params.get("max-keys", "1000"))

        # Separate raw prefix (for XML response) from normalized prefix (for DB queries)
        prefix_for_db = raw_prefix.lstrip("/").rstrip("/")

        # ListObjects V1 (no list-type=2) pages with ?marker=<last key> instead of a
        # continuation token. Ignoring it returns page one forever (an endless client loop).
        is_v1 = request.query_params.get("list-type") != "2"
        marker = request.query_params.get("marker", "") if is_v1 else ""

        # V2 starts after ?start-after= on the first page; the continuation token of a
        # later page takes precedence (the client sends both).
        start_after = "" if is_v1 else request.query_params.get("start-after", "")

        # Decode keyset cursor from continuation-token query param
        continuation_tok = request.query_params.get("continuation-token", "")
        after_key = marker or start_after
        if continuation_tok:
            try:
                after_key = base64.urlsafe_b64decode(
                    continuation_tok.encode() + b"=="   # safe re-padding
                ).decode()
            except Exception:
                after_key = ""

        listing = get_listing(request)
        if not delimiter:
            # Flat listing (no delimiter): recursively list all files under prefix
            objects = await listing.list_files_under(
                prefix_for_db, after_key=after_key, limit=max_keys + 1
            )

            # Check truncation: we fetched max_keys + 1 to detect if more results exist
            is_truncated = len(objects) > max_keys
            if is_truncated:
                objects = objects[:max_keys]

            # Compute next continuation token: base64-encode the last object's path
            next_key = objects[-1].path if is_truncated and objects else None
            next_token = _continuation_token(next_key) if next_key else None

            key_count = len(objects)
            common_prefixes = []
        else:
            # Delimited listing: only direct children. Files are objects and folders
            # (including those only implied by deeper keys) are common prefixes.
            children = await listing.list_folder(prefix_for_db, must_exist=False)
            objects_by_key = {f.path: f for f in children.files}
            all_prefixes = {f"{folder.path}/" for folder in children.folders}

            # Objects and prefixes share one sorted keyspace, and each counts towards max_keys
            keys = sorted(key for key in (*objects_by_key, *all_prefixes) if key > after_key)
            page = keys[:max_keys]
            is_truncated = bool(page) and len(keys) > max_keys

            next_key = page[-1] if is_truncated else None
            next_token = _continuation_token(next_key) if next_key else None
            objects = [objects_by_key[key] for key in page if key in objects_by_key]
            common_prefixes = [key for key in page if key not in objects_by_key]
            key_count = len(page)

        # Build response
        return Response(
            content=build_list_objects_v2(
                bucket="storage",
                prefix=raw_prefix if raw_prefix else "",
                delimiter=delimiter if delimiter else None,
                objects=objects,
                common_prefixes=common_prefixes,
                key_count=key_count,
                max_keys=max_keys,
                is_truncated=is_truncated,
                next_continuation_token=next_token,
                v1_marker=marker if is_v1 else None,
                next_marker=next_key if is_v1 and is_truncated else None,
            ),
            media_type="application/xml",
            status_code=200,
        )
    except InvalidPath:
        return Response(
            content=build_error("InvalidArgument", "Invalid prefix", raw_prefix),
            media_type="application/xml",
            status_code=400,
        )
    except Exception as e:
        logger.error("ListObjectsV2 error: %s", e, exc_info=True)
        return Response(
            content=build_error("InternalError", "Failed to list objects"),
            media_type="application/xml",
            status_code=500,
        )
