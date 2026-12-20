# PythOwnCloud Server (POC)

Lightweight self-hosted cloud storage API, built for Raspberry Pi.

After bringing my old Pi3 back to life, I decided to clear out the files I have on Google Drive and save them to local external drives. I've been working quite a bit with [Nextcloud](https://nextcloud.com/), trying to optimize it for a Raspberry Pi 3 (1GB of RAM, a 32-bit OS). I did it, but sometimes it crashes.

So I decided to build my own server in Python. This project is about building a file server that allows me to:

- Save any type of file and browse from any device (including a web browser).
- Periodically upload photos and videos from my mobile phone.
- View photos and videos from my computers (Windows and Linux).

## Installation

With Docker (the deployed server; same env vars, database and data paths as before):

```bash
docker compose up -d --build
```

From source with Python 3.12+:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install '.[server]'            # FastAPI, uvicorn, SQLite driver, templates/static
```

The core (`pythowncloud.domain` and `pythowncloud.application`) has no third-party dependencies and can be installed on its own with `pip install .`. For development, install the test extra too:

```bash
pip install -e '.[server,test]'
pytest
```

The repository runs with `uvicorn entrypoint:app`. An installed package (outside the repo) starts with the app factory:

```bash
uvicorn --factory pythowncloud.infrastructure.fast_api:create_server_app --host 0.0.0.0 --port 8000 --workers 1
```

To run several worker processes, start it with `python -m pythowncloud`, which reads `POC_HOST`, `POC_PORT` and `POC_WORKERS` (the Docker image does this):

```bash
POC_WORKERS=3 python -m pythowncloud
```

With more than one worker, the workers share the upload and ffmpeg limits, the scan (only one runs at a time, and `GET /api/scan` reports it from any worker), the upload cleanup and the listing cache through lock files in `locks/` inside the upload staging dir (`POC_TUS_UPLOAD_DIR`). That dir must be on a local filesystem (`flock`), not NFS or SMB. Any change made through one worker clears every worker's listing cache. Each worker takes about 60 MB of RAM: 3 workers plus 2 ffmpeg thumbnails fit in the 600 MB container limit. Do not start several workers with `uvicorn --workers` directly: `python -m pythowncloud` also sets up the database before the workers start.

## Quick Start

```bash
# 1. Generate an API key
python3 -c "import secrets; print(secrets.token_urlsafe(32))"

# 2. Generate a password hash for the web UI (scrypt)
python3 -c "import getpass; from pythowncloud.passwords import hash_password; print(hash_password(getpass.getpass()))"

# 3. Create .env from template
cp .env.example .env
# Edit .env and set your POC_API_KEY, POC_LOGIN_PASSWORD_HASH and POC_S3_SECRET_KEY

# 4. Adjust docker-compose.yml volume path to your external drive

# 5. Build and run
docker compose up -d --build

# 6. Test
curl -s http://localhost:8000/health
```

## Authentication

Three authentication methods are supported:

| Method | Used by | Header / Mechanism |
| ------ | ------- | --- |
| API Key | REST API (curl, scripts) | `X-API-Key: <key>` |
| Session Cookie | Web UI | Login form, 7-day cookie |
| HTTP Basic Auth | WebDAV | Username: anything, Password: your login password |

## Web UI

Open `http://<your-tailscale-ip>:8000/` in a browser to access the file manager. Features include:

- Browse directories with thumbnail previews for images and videos
- Click images to open a full-size lightbox viewer with keyboard navigation
- Click audio/video files to play them inline
- Drag files from your desktop into the browser to upload
- Upload progress tracking with per-file progress bars
- Move files between folders via the "Move to..." dialog
- Create and delete folders
- Search files by name, extension, or date range via the API

## WebDAV

Mount as a native drive on any operating system via `/dav/`.

```bash
# macOS — Finder > Go > Connect to Server
# Windows — Map Network Drive
# Linux — davfs2 or file manager

http://<your-tailscale-ip>:8000/dav/
```

Authentication uses HTTP Basic Auth — any username, your login password.

### rclone example

```ini
[poc]
type = webdav
url = http://<your-tailscale-ip>:8000/dav/
vendor = other
user = user
pass = <your-password>
```

```bash
rclone copy ./photos poc:/photos/2025/
```

## API Reference

All API endpoints require the `X-API-Key` header.

```bash
KEY="your-api-key-here"
```

### List files

```bash
# List root
curl -s -H "X-API-Key: $KEY" http://localhost:8000/files/ | python3 -m json.tool

# List a subdirectory
curl -s -H "X-API-Key: $KEY" http://localhost:8000/files/documents/ | python3 -m json.tool
```

### Download a file

```bash
curl -H "X-API-Key: $KEY" http://localhost:8000/files/documents/myfile.txt -o myfile.txt
```

### Upload a file

```bash
# Multipart form
curl -X PUT \
  -H "X-API-Key: $KEY" \
  -F "file=@./myfile.txt" \
  http://localhost:8000/files/documents/myfile.txt

# Raw stream (alternative)
curl -X PUT \
  -H "X-API-Key: $KEY" \
  --data-binary @./myfile.txt \
  http://localhost:8000/files/documents/myfile.txt
```

### Delete a file

```bash
curl -X DELETE -H "X-API-Key: $KEY" http://localhost:8000/files/documents/myfile.txt
```

### Delete a directory

```bash
curl -X DELETE -H "X-API-Key: $KEY" http://localhost:8000/dirs/documents/old-folder
```

### Create a directory

```bash
curl -X POST -H "X-API-Key: $KEY" http://localhost:8000/mkdir/documents/2026/
```

### Move a file

```bash
curl -X POST \
  -H "X-API-Key: $KEY" \
  -H "Content-Type: application/json" \
  -d '{"source": "photos/sunset.jpg", "destination": "photos/2025/sunset.jpg"}' \
  http://localhost:8000/files/move
```

### Search files

```bash
curl -s -H "X-API-Key: $KEY" "http://localhost:8000/api/search?q=sunset&extension=jpg" | python3 -m json.tool
```

### Trigger filesystem scan

```bash
curl -X POST -H "X-API-Key: $KEY" http://localhost:8000/api/scan
```

The scan runs in the background. Check whether it is still running, and read the summary of the last scan that finished (files scanned and updated, thumbnails generated, errors, duration), whatever `POC_LOG_LEVEL` is:

```bash
curl -s -H "X-API-Key: $KEY" http://localhost:8000/api/scan | python3 -m json.tool
```

Thumbnails are generated by `POC_THUMB_MAX_CONCURRENT` parallel ffmpeg jobs while the scan keeps walking and hashing. Hashing reads one file at a time by default (`POC_SCAN_HASH_WORKERS=1`), which suits a spinning disk; raise it on an SSD.

A scan hashes new and changed files, and also files indexed without an MD5 (by versions from before S3 support), so the first one after an upgrade can take long. Until a file has an MD5, S3 reports a placeholder ETag containing `-`, which clients don't check. If such a file's contents no longer match its stored SHA-256 although its size and time do, the scan keeps the old entry, logs a warning and counts an error.

## S3-Compatible API

AWS S3-compatible API at `/storage/` for programmatic access and rclone integration. Supports:

- Single-object operations: GET, PUT, HEAD, DELETE
- Bucket operations: ListBuckets, CreateBucket (idempotent), HeadBucket, ListObjects (V1 and V2)
- Multipart uploads: InitiateMultipartUpload, UploadPart, CompleteMultipartUpload, AbortMultipartUpload, ListParts
- Streaming uploads with MD5 validation
- Atomic directory creation (trailing-slash PUT)

Authentication uses AWS Signature V4 (UNSIGNED-PAYLOAD mode for HTTP requests).

### rclone S3 example

```ini
[poc-s3]
type = s3
provider = Other
access_key_id = pythowncloud
secret_access_key = <your-s3-secret-key>
endpoint = http://<your-tailscale-ip>:8000/
region = us-east-1
```

```bash
rclone copy ./photos poc-s3:storage/photos/2025/
```

The only bucket is `storage`; the endpoint (`http://host:8000/`) plus the bucket name gives `/storage/...`.

Configuration via environment variables:

| Variable | Description | Default |
| --- | --- | --- |
| `POC_S3_ACCESS_KEY` | AWS access key ID | `pythowncloud` |
| `POC_S3_SECRET_KEY` | AWS secret access key | required |
| `POC_S3_REGION` | AWS region (arbitrary but must match client) | `us-east-1` |

## Configuration

Copy `.env.example` to `.env` and adjust as needed.

| Variable | Description | Default |
| --- | --- | --- |
| `POC_API_KEY` | API key for REST access | required |
| `POC_LOGIN_PASSWORD_HASH` | scrypt hash of web UI / WebDAV password (`pythowncloud.passwords.hash_password`) | required |
| `POC_DATA_FOLDER` | Host directory to mount as storage | required |
| `POC_STORAGE_PATH` | Storage path inside container | `/data` |
| `POC_DB_PATH_DIR` | Directory for the SQLite database (separate from storage) | same as storage |
| `POC_THUMBNAILS_DIR` | Directory for generated thumbnails (relocatable to faster storage) | `.thumbnails/` inside storage |
| `POC_TUS_UPLOAD_DIR` | Directory for incomplete-upload staging (relocatable to faster storage) | `.uploads/` inside storage |
| `POC_SESSION_TTL_DAYS` | Web UI session cookie lifetime | `7` |
| `POC_THUMB_IDLE_SECONDS` | Background thumbnails of uploads start once no upload has arrived for this long | `10` |
| `POC_THUMB_QUEUE_MAX` | Uploads kept waiting for a background thumbnail; beyond it the oldest are left to the scan | `10000` |
| `POC_THUMB_NICE` | `nice` value of thumbnail ffmpeg processes, so uploads get the CPU first (`0`: normal priority) | `19` |
| `POC_THUMB_MAX_CONCURRENT` | Max ffmpeg thumbnail jobs at once (also the scan's thumbnail workers) | `2` |
| `POC_THUMB_FFMPEG_TIMEOUT_SECONDS` | Kill a thumbnail ffmpeg that runs longer than this, so a broken file can't block thumbnail generation | `60` |
| `POC_SCAN_HASH_WORKERS` | Files the scan stats and hashes at once; keep `1` on spinning or USB 2.0 disks | `1` |
| `POC_UPLOAD_BUFFER_BYTES` | Upload bytes gathered before each disk write and hash in a worker thread; small values make every upload pay a thread hand-off per network chunk | `1048576` (1 MiB) |
| `POC_S3_ACCESS_KEY` | S3 API access key ID | `pythowncloud` |
| `POC_S3_SECRET_KEY` | S3 API secret access key | required |
| `POC_S3_REGION` | S3 region (arbitrary but must match client) | `us-east-1` |
| `POC_S3_MAX_CONCURRENT_UPLOADS` | Max parallel S3 upload streams (PutObject + UploadPart); extra ones wait, then get `503 SlowDown` | `2` |
| `POC_S3_UPLOAD_QUEUE_TIMEOUT_SECONDS` | How long an upload waits for a free slot before `503 SlowDown` | `60` |
| `POC_WORKERS` | uvicorn worker processes started by `python -m pythowncloud` (the Docker image); `3` suits a Pi 3, leaving a core for other services | `1` |
| `POC_LOG_LEVEL` | Log level of the application loggers (`DEBUG`, `INFO`, `WARNING`, `ERROR`); `INFO` logs every S3 request | `INFO` |

### Separate database storage

On a Raspberry Pi you may want to keep the database on the SD card (faster random I/O) while files live on a large USB drive:

```env
POC_DATA_FOLDER=/mnt/external
POC_DB_PATH_DIR=/home/pi/poc-db
```

### Faster storage for write-heavy folders

`.thumbnails/` (generated thumbnails) and `.uploads/` (staging area for incomplete uploads) see far more write activity than the files themselves. On systems with a second, faster disk (internal NVMe/SSD), you can move them out of the data drive:

```env
POC_THUMBNAILS_DIR=/cache/thumbnails
POC_TUS_UPLOAD_DIR=/cache/uploads
```

Both are optional — when unset, the folders stay as hidden directories inside `POC_STORAGE_PATH` as before. The server creates them (including parent directories) at startup. Moving `.uploads` means in-flight uploads are staged on the new disk; completed files always land in `POC_STORAGE_PATH`. With `docker-compose.yml`, set `POC_CACHE_DIR` to the host folder and point the two variables at its `/cache` mount.

### Docker + Tailscale: real client IPs

If requests arriving over Tailscale show up in the logs as the Docker gateway (`172.19.0.1`) instead of the client's `100.x.y.z` address, Tailscale is masquerading (SNAT) traffic it forwards to the container. By default it does this for forwarded traffic so that subnet routers work, but it gains nothing here unless the host advertises subnet routes. Turn it off on the host:

```bash
sudo tailscale set --snat-subnet-routes=false
```

- Affects all Tailscale traffic forwarded by the host, not just this container. If you ever advertise subnet routes, set it back to `true` or LAN devices will not be able to reply.
- The setting is stored in Tailscale's prefs, so it survives restarts and reboots.
- LAN clients (`192.168.x.x`) are not affected.
- Alternatives: `network_mode: host` in `docker-compose.yml` (gives up network isolation), or, behind a reverse proxy, `--proxy-headers --forwarded-allow-ips=...` on uvicorn.

## Architecture

The server is split into hexagonal layers:

- `pythowncloud/domain/` — entities, events, exceptions and ports (`FileIndex`, `BlobStore`, `Staging`, `MultipartStore`, `Thumbnails`, `ListingCache`, `SessionStore`, `EventPublisher`); standard library only.
- `pythowncloud/application/` — use cases (`ListingService`, `StorageService`, `UploadService`, `MultipartService`, `ReconcileService`) and path validators; standard library + domain only.
- `pythowncloud/infrastructure/` — SQLite, local-disk and in-memory adapters, the event bus, HTTP handlers (`handlers/`), XML builders (`schemas/`), `container.py` wiring and `fast_api.py` with `create_app(container=None)`. `pythowncloud/main.py` is just `app = create_app()`.

`build_default_container()` wires SQLite and the local disk; `build_memory_container()` wires in-memory adapters, so `create_app(container)` can serve listing, upload, delete, move, copy, search and login without a database or disk. Downloads still read `POC_STORAGE_PATH` through `safe_path`, and auth reads settings, so an in-memory app does not serve file contents.

```
┌──────────────────────────────────────────────────────────┐
│  Client (curl / WebDAV / browser / rclone / S3 client)   │
│                    │                                     │
│              Tailscale VPN                               │
│                    │                                     │
│    ┌───────────────▼─────────────────┐                   │
│    │     PythOwnCloud Server (POC)   │                   │
│    │     FastAPI + uvicorn           │                   │
│    │     REST API  /files/           │                   │
│    │     WebDAV    /dav/             │                   │
│    │     S3        /storage/         │                   │
│    │     SQLite + LRU cache          │                   │
│    │     ffmpeg (thumbnails)         │                   │
│    │     ~30-50 MB RAM               │                   │
│    └───────────────┬─────────────────┘                   │
│                    │                                     │
│         ┌─────────▼──────────┐                           │
│         │  /mnt/external     │                           │
│         │  5TB ext4 drive    │                           │
│         │  ├── files...      │                           │
│         │  ├── .thumbnails/  │                           │
│         │  ├── .uploads/     │                           │
│         │  └── .pythowncloud │                           │
│         │       .db          │                           │
│         └────────────────────┘                           │
└──────────────────────────────────────────────────────────┘
```

## Bulk Upload Behavior

An upload answers as soon as the file is stored and indexed: its thumbnail is queued and made in the background, once no upload has arrived for `POC_THUMB_IDLE_SECONDS` (a long upload in progress counts as activity). So a bulk upload (rclone sync, WebDAV copy, a phone backup) keeps the CPU and the disk to itself. ffmpeg runs at `nice` `POC_THUMB_NICE` (19 by default), so thumbnails, whether queued, made by a scan or asked for by the browser, only get the CPU that requests leave.

The queue lives in memory: thumbnails a restart loses are made by the next scan or when first viewed.

## Roadmap

- **Phase 1** ✅ Core file API (GET/PUT/DELETE, auth, directory listing)
- **Phase 2** ✅ SQLite metadata tracking, web file browser with login
- **Phase 3** ✅ Thumbnail generation (ffmpeg), LRU cache for listings
- **Phase 4** ✅ UI polish: image lightbox, media playback, drag-upload, file move
- **Phase 5** ✅ WebDAV server, S3-compatible API with multipart uploads, background thumbnail generation after uploads
- **Phase 6** — Mobile photo auto-upload client, desktop sync agent
