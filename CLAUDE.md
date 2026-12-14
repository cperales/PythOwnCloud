# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

PythOwnCloud (POC) is a lightweight self-hosted cloud storage server built with FastAPI, optimized for Raspberry Pi 3 (1GB RAM, USB 2.0 storage). It exposes three protocols over a single uvicorn instance:

- **REST API** (`/files/`, `/api/`, `/mkdir/`, `/dirs/`) — programmatic access with API key auth
- **WebDAV** (`/dav/`) — native filesystem mounting with HTTP Basic Auth
- **S3-compatible API** (`/storage/`) — AWS S3 protocol for rclone/S3Drive with Signature V4 auth
- **Web UI** (`/browse/`, `/login`) — browser-based file manager with session cookie auth

## Commands

```bash
# Install for development and run tests (uses temp storage, no Docker needed)
pip install -e '.[server,test]'
pytest

# Run a single test file
pytest tests/test_api.py

# Run a single test
pytest tests/test_api.py::TestUpload::test_put_file

# Run locally (requires .env with POC_API_KEY, POC_LOGIN_PASSWORD_HASH, POC_S3_SECRET_KEY)
uvicorn entrypoint:app --host 0.0.0.0 --port 8000 --workers 1

# Several workers (POC_WORKERS; what the Docker image runs)
POC_WORKERS=3 python -m pythowncloud

# Installed package outside the repo (app factory)
uvicorn --factory pythowncloud.infrastructure.fast_api:create_server_app --host 0.0.0.0 --port 8000 --workers 1

# Build and run with Docker
docker compose up -d --build

# Generate secrets
python3 -c "import secrets; print(secrets.token_urlsafe(32))"                                    # API key
python3 -c "from pythowncloud.passwords import hash_password; print(hash_password('yourpass'))"   # password hash
python3 -c "import secrets; print(secrets.token_hex(32))"                                         # S3 secret
```

## Architecture

**Entry point**: `entrypoint.py` → `pythowncloud/main.py`, which is only `app = create_app()`. `pythowncloud/infrastructure/fast_api.py` holds `create_app(container=None)` (default: `default_container`) with the lifespan, middleware, 404 handler, static mount and routers, and `create_server_app()`, which also calls `configure_logging()` (for `uvicorn --factory`; `create_app` leaves logging alone). Tests patch `fast_api.run_scan`, not `main.run_scan`.

**Configuration**: `pythowncloud/config.py` uses Pydantic BaseSettings with `env_prefix="POC_"`. All settings come from `.env` or environment variables. `POC_THUMBNAILS_DIR` and `POC_TUS_UPLOAD_DIR` optionally relocate the two write-heaviest folders (thumbnails, upload staging) to faster storage; when unset they stay as hidden `.thumbnails/` and `.uploads/` inside `POC_STORAGE_PATH`.

**Database**: aiosqlite (async SQLite) with WAL mode. Schema has `files` table (path as PK, checksums, metadata) and `sessions` table. DB can live on a separate, faster disk (`POC_DB_PATH_DIR`) from file storage (`POC_STORAGE_PATH`).

**Auth is split across three modules**:
- `auth.py` — API key, session cookie, HTTP Basic Auth (REST/WebDAV/Web UI); sessions go through the `SessionStore` port (`container.sessions`)
- `s3_auth.py` — AWS Signature V4 HMAC-SHA256 verification (S3 API)
- `s3_chunked.py` — decodes `aws-chunked` upload bodies (S3 API, issue #46)
- `passwords.py` — scrypt hashing for login passwords

**Handlers** (`pythowncloud/infrastructure/handlers/`):
- `files.py` — GET/PUT/DELETE files, `/health` endpoint (asks `container.index.available`)
- `dirs.py` — mkdir, rmdir
- `browse.py` — HTML file browser, thumbnail serving
- `login.py` — session management
- `search.py` — file search, filesystem scan trigger (passes `request.app.state.container` to `scanner.run_scan`)
- `webdav.py` — full WebDAV (PROPFIND, MKCOL, MOVE, COPY, etc.)
- `s3.py` — S3 single-object ops, bucket ops, multipart uploads; logger is `pythowncloud.infrastructure.handlers.s3`

**Handler mounting**: each router is mounted once in `fast_api.create_app`. WebDAV has the `/dav` prefix. The S3 router has no prefix: its only bucket is `storage`, so clients use `http://host:8000/` as the endpoint and objects live at `/storage/{key}`. There is no `/s3/` prefix. `fast_api.py` detects S3 requests by their auth (`AWS4-HMAC-SHA256` header or `X-Amz-Signature` query param): the S3 logging middleware logs them, and the 404 handler answers them with an S3 XML error instead of JSON. `GET /` dispatches to ListBuckets for S3-authenticated requests and otherwise redirects to `/browse/`. The 405 handler also answers S3 requests with XML (`MethodNotAllowed`). DeleteBucket (`DELETE /storage`) never removes the root: 409 `BucketNotEmpty` while any file is indexed, else 403 `AccessDenied`. DeleteObjects (`POST /storage?delete`, also `/storage/?delete`) deletes each key through `StorageService` like DeleteObject (missing keys reported as `<Deleted>`, root keys as `<Error>`), checks `Content-MD5`, and takes at most 1000 keys. S3 has no folders, so after DeleteObject and DeleteObjects the handler calls `StorageService.prune_empty_parents` (once per request): each parent folder left empty is removed (`rmdir`, never `rmtree`, so an upload that arrives first wins), from disk and the index, up to the first folder still in use and never the root. OS artefacts (`.DS_Store`, `._*`, `Thumbs.db`, `desktop.ini`, see `storage.is_disposable`) don't keep a folder and go with it; any other entry, hidden ones included, does. A folder key (`DELETE dir/`) still deletes the folder recursively. REST, WebDAV and the browser keep folders (issue #47).

**Key modules**:
- `thumbnails.py` — ffmpeg-based WebP thumbnail generation with burst detection (defers during bulk uploads to avoid Pi 3 resource contention). ffmpeg runs with `-threads 1` before `-i` (decoder threads each allocate frames), video seeks on the input (`-ss` before `-i`, retried without it for clips under 1 s), and `thumb_ffmpeg_timeout_seconds` kills a hung ffmpeg so it can't hold an ffmpeg slot (a cancelled caller kills its ffmpeg too). `generate_thumbnail` returns a `ThumbnailResult` (domain port): `MADE`, `NONE` (nothing to show: an empty file, which runs no ffmpeg, or audio whose ffmpeg report lists an Audio stream but no Video one, i.e. no cover art; logged at DEBUG only; the scan doesn't queue empty files) or `FAILED` (one WARNING per file, `Thumbnail failed for <source> (ffmpeg rc=N): <last stderr line>`; `_ffmpeg` itself only logs timeouts, naming the input) (issue #44)
- `scanner.py` — `run_scan(container=None)`, the scan's entry point: runs the container's `ReconcileService` with the settings, then purges expired sessions through `container.sessions`. `GET /api/scan` (`infrastructure/handlers/search.py`) returns the running flag and the last scan's summary. The summary's `errors` counts exceptions and damaged files; `thumbnail_failures` counts `FAILED` thumbnails (also `thumb_failures=` in the "Scan complete" log line). Failures are not remembered: every scan retries files without a thumbnail.
- `s3_chunked.py` — `AwsChunkedDecoder` strips the `aws-chunked` framing (`x-amz-content-sha256: STREAMING-*` or `Content-Encoding: aws-chunked`, the aws CLI v2 default) from S3 PutObject/UploadPart bodies while they stream (issue #46). `_verify_payload` then checks Content-Length against the framed size, `x-amz-decoded-content-length` against the stored size, and the trailer checksums: crc32, sha1 and sha256 are verified (`BadDigest`), crc32c and crc64nvme (the aws CLI default) are accepted unchecked. Chunk signatures are stripped, not verified (the seed signature is). Other `STREAMING-*` variants (SigV4a) get 501 `NotImplemented`, never a framed file.
- `helpers.py` — path safety for the handlers that still take paths themselves (downloads), checksums, breadcrumbs
- `responses.py` — `DisconnectAwareFileResponse`, a `FileResponse` that stops reading the file when the client disconnects

**XML builders**: `infrastructure/schemas/s3_xml.py` (S3 responses) and `webdav_xml.py` (PROPFIND responses) use ElementTree.

**Hexagonal layers** (issue #24/#36):
- `domain/` — entities (`StoredFile`, `Folder`, `FolderListing`, `IndexRecord`), ports (`FileIndex` with `is_empty()`, `BlobStore` with `remove_folder_if_empty()`, `Staging`, `MultipartStore`, `Thumbnails` whose `generate` returns a `ThumbnailResult`, `ListingCache`, `SessionStore` with `available` / `create` / `valid` / `delete` / `purge_expired`, `EventPublisher`), events (`FolderCreated`, `EntryDeleted`, `EntryMoved`, `EntryCopied`, `FileStored`, `IndexReconciled`) and exceptions (`NotFound`, `NotAFolder`, `IsAFolder`, `AlreadyExists`, `InvalidPath`, `RootNotAllowed`, `TooLarge`, `NoSuchUpload`, `InvalidUploadPart`). Standard library only.
- `application/` — use cases (`services/listing.py`: `ListingService`; `services/storage.py`: `StorageService` with `delete`, `prune_empty_parents` (S3 only), `make_folder`, `move`, `copy`; `services/uploads.py`: `UploadService`, in three steps `check_target` → `receive` → `store` so each protocol can check the body in between; `services/multipart.py`: `MultipartService`; `services/reconcile.py`: `ReconcileService`, the scan) and validators (`validators/paths.py`: `normalize_path`). Standard library + domain only; `tests/test_layering.py` enforces both rules.
- `infrastructure/` — adapters: `SqliteFileIndex` (wraps `db.py`), `SqliteSessionStore` (wraps the session queries in `db.py`), `LocalDiskBlobStore` (blocking disk work in `asyncio.to_thread`), `LocalStaging` (`repositories/local_staging.py`: temp files in the staging dir, `finalize_upload()` / `finalize_upload_async()` cross-device-safe completion, and the periodic cleanup of abandoned uploads and orphaned staged copies), `LocalMultipartStore` (`.meta` JSON and `.part.N` files in the staging dir), `TTLListingCache`, `LocalThumbnails` (over `thumbnails.py`), and in-memory ones for tests (`InMemorySessionStore`, etc.); `events/` has the `InProcessEventBus` and its subscribers (listing cache, thumbnails); `container.py` wires them (`default_container`, put in `app.state.container` by `create_app`; `build_memory_container()` wires in-memory adapters). `Container.startup()`/`shutdown()` open/close the DB, create the schema and staging/thumbnail dirs and run the upload cleanup for the server container; the memory container's are no-ops. The initial scan of an empty index stays in the `fast_api.lifespan` (via `FileIndex.is_empty()`); it runs through `scanner.run_and_record` like `POST /api/scan`, so the two can't overlap and `GET /api/scan` reports it, errors included. `handlers/dependencies.py` has `get_index` / `get_listing` / `get_storage_service` / `get_upload_service` / `get_multipart_service` for handlers.
- Packaging is `pyproject.toml`: core has no dependencies, `[server]` holds the pinned server packages, `[test]` holds pytest and httpx; `templates/*` and `static/*` are package data. An in-memory app serves listing, upload, delete, move, copy, search and login, not file contents (downloads still use `settings.storage_path` through `safe_path`, auth reads `settings`).
- Every folder listing (REST, browse, WebDAV PROPFIND, S3 ListObjects) goes through `ListingService`, and listings come only from the database (no disk fallback). Every delete, folder creation, move and copy goes through `StorageService`: it changes the disk, then the index (failures logged, the scan repairs), then publishes an event; the listing cache and thumbnails follow the events, never the handlers. Every upload goes through `UploadService` the same way and publishes `FileStored`; the thumbnail subscriber does the burst counting. Handlers keep only their protocol's API rules (REST `DELETE /files` refuses folders, WebDAV `Overwrite` and no upload size limit, S3 `missing_ok` deletes and pruning empty folders, upload slots and body digests). The `FileIndex` contract says a listing includes folders only implied by deeper paths (S3 uploads create no folder rows); `tests/test_file_index_contract.py` checks it on every adapter. Search (`GET /api/search`) calls `FileIndex.search`, which returns `IndexRecord`s: the stored rows, sent as they are.
- The scan (`ReconcileService`) runs in three stages joined by bounded queues: walk → `scan_hash_workers` metadata workers → `thumb_max_concurrent` thumbnail workers. Workers log and count a failing item instead of dying, since a dead worker would block the walk on a full queue. Uploads go on during a scan, so it looks again before writing (the file may have changed while being hashed) and before removing (a second walk, only when something seems gone). `BlobStore.walk()` never enters hidden folders or folder links, and leaves out links that are dangling or lead outside storage. A file with the indexed size and time is not hashed again unless its row has no MD5 (rows older than the column); if that hash disagrees with the stored SHA-256, the row is kept and counted as an error. It publishes `IndexReconciled`, which clears the listing cache.

## Key Patterns

- **Streaming uploads**: All uploads (REST, WebDAV, S3) are streamed by `UploadService` into a staged file in the staging dir (written and hashed off the loop, in batches of `upload_buffer_bytes`, 1 MiB by default, so there is one thread hand-off per batch rather than per network chunk, issue #15), then `BlobStore.put` moves it with `finalize_upload_async()` — never a bare `os.replace()`: the staging dir (`POC_TUS_UPLOAD_DIR`) may live on a different filesystem from storage, where `os.replace` fails with EXDEV. The helper falls back to a staged copy (hidden `.poc-staging-<uuid>` next to the target, recorded by a `staged-<uuid>` marker in the staging dir so the periodic cleanup removes it after a crash) + fsync + replace, in a worker thread so the event loop keeps serving other requests. Likewise, deletes, moves and copies go through `StorageService`, whose disk adapter runs `rmtree`/`move`/`copy`/hashing off the loop. `put`, `move` and `copy` make the target's parent folders through `local_disk._into_parent`, which makes them again and retries when an S3 delete pruned them in between (issue #47). S3 multipart concatenates parts with incremental SHA256 hashing.
- **File downloads**: S3 GET and HEAD send the indexed MD5 as the ETag (rclone checks downloads against it), or `s3_xml.placeholder_etag` (not 32 hex) when the index is stale or has no MD5; ListObjects sends the same placeholder for files without one. Serve files with `responses.DisconnectAwareFileResponse`, never a bare `FileResponse`. With the pinned Starlette and uvicorn, a plain `FileResponse` keeps reading the whole file after the client hangs up (issue #27).
- **Path safety**: services validate paths with `application.validators.normalize_path` (`allow_root=False` raises `RootNotAllowed` for anything deleted, moved or overwritten; `""`, `"."` and `"d/.."` are the root) and the disk adapter blocks symlink escapes. Downloads still use `helpers.safe_path()`.
- **Burst-aware thumbnails**: the `FileStored` subscriber calls `thumbnails.record_upload()`. `thumbnails.should_defer_thumbnail()` gates whether to generate thumbnails inline.
- **Workers**: `python -m pythowncloud` (`pythowncloud/__main__.py`, the Docker `CMD`) runs uvicorn with `POC_WORKERS` workers (default 1); with more than one it first runs `db.prepare()` (WAL mode and schema, so workers starting together don't get "database is locked"). State the workers share lives in `container.coordination` (`infrastructure/coordination.py`): S3 upload slots, ffmpeg slots (`thumbnails.use_slots`), the scan (`try_start`/`finish`/`running`/`last`, used by the lifespan's initial scan and `/api/scan`), the exclusive upload cleanup and the multipart `.meta` lock. With one worker these are in-process (`Coordination.local`); with more, `Coordination.files` uses `flock` lock files in `settings.lock_path` (`<staging dir>/locks/`), and the listing cache is `SharedTTLListingCache` (any change clears every worker's cache through a token file). Burst detection counts per worker (threshold divided by the worker count); `_thumb_exists_cache` stays per worker (at worst a thumbnail icon is shown or hidden for up to 60 s). SQLite waits up to 30 s for a writer in another worker (`busy_timeout`).
- **Hidden files**: Files/dirs starting with `.` are filtered from listings (`.thumb/`, `.uploads/`, `.pythowncloud.db`).

## Testing

Tests use FastAPI's `TestClient` with session-scoped fixtures that override `config.settings` to point at temp directories. No running server or Docker needed. Test files: `test_api.py` (REST), `test_phase2.py` (sessions/login), `test_webdav.py` (WebDAV), `test_s3_*.py` (S3 auth, buckets, listing, objects, uploads incl. aws-chunked bodies and their trailer checksums, `test_s3_bulk_delete.py` for DeleteObjects/DeleteBucket/405 XML), `test_browse_ui.py` and `test_favicon.py` (Web UI), `test_logging.py`, `test_uploads_cleanup.py`, `test_cache_dirs.py` (relocated thumbnails/uploads dirs incl. simulated EXDEV, a non-blocking cross-device copy, orphaned staged copies, directory deletes with thumbnails), `test_download_disconnect.py` (downloads stop when the client hangs up, including one test against a real uvicorn), `test_scanner.py` (scan reconciliation, parallel thumbnail limit, bounded queues, error handling, `GET /api/scan`), `test_reconcile_service.py` (`ReconcileService` on in-memory adapters, incl. changes made during a scan), `test_search_scan_http.py` (search rows, uploads during a scan, large removals, hidden folders, symlinks), `test_listing_service.py` (`ListingService` on in-memory adapters, no HTTP), `test_file_index_contract.py` (same `FileIndex` assertions on the in-memory and SQLite adapters), `test_session_store.py` (same `SessionStore` assertions on the in-memory and SQLite adapters), `test_app_factory.py` (`create_app(build_memory_container())` over HTTP: login, listing, upload, move, copy, search, scan, no DB file created, two apps share no state), `test_listing_cache.py` (cache invalidation, and REST/browse/WebDAV/S3 listing the same folders), `test_layering.py` (no framework imports in `domain/` and `application/`), `test_storage_service.py` (`StorageService` on in-memory adapters: delete/mkdir/move/copy rules, pruning empty parents, events, index failures), `test_prune_empty_folders.py` (S3 deletes removing empty folders from disk, WebDAV and S3 listings; REST/WebDAV deletes keeping them; the disk adapter's `remove_folder_if_empty` with links and artefacts; an upload whose folder is pruned meanwhile), `test_storage_http.py` (the same over HTTP: WebDAV overwrite, folder copies indexed, thumbnails following folder moves, every protocol listing the same entries, copies not blocking the loop), `test_upload_service.py` (`UploadService` and `MultipartService` on in-memory adapters), `test_upload_http.py` (the same over HTTP: conflicts with files and folders, multipart edge cases and on-disk format, symlinks, WebDAV without a limit, writes not blocking the loop), `test_workers.py` (several workers: lock-file slots across processes, one scan, shared listing cache, multipart parts from two processes, three SQLite writers, the launcher, and `python -m pythowncloud` with two workers end to end), `test_thumbnails.py` (ffmpeg timeout and cancellation, `-threads 1` and input-seek arguments, real-ffmpeg thumbnails incl. a clip under 1 s, audio with and without cover art, failure warnings naming the file; skipped without ffmpeg).

## Deployment

Docker image based on `python:3.14-slim` with ffmpeg and tini. It copies `pyproject.toml` and an empty package first to cache `pip install '.[server]'`, then copies the code and runs `pip install --no-deps .`. The image runs `python -m pythowncloud` (`POC_WORKERS` workers); `entrypoint.py` (`uvicorn entrypoint:app`) stays for single-worker development. Runs as non-root user `poc`. Memory target: ~30-50MB RAM, 600MB container limit (`mem_limit` in `docker-compose.yml`). CI installs `-e '.[server,test]'`, checks a clean `pip install .` imports `domain` and `application`, runs pytest, and runs a Docker healthcheck build on every push.
