"""
Staging adapter: upload temp files, their move into storage, and cleanup.

LocalStaging is the Staging port. The periodic cleanup removes abandoned uploads older than configured age:
- .meta file: metadata JSON with upload_id, created_at
- .part.* files: numbered part data files
- .part.* files whose .meta is gone, and tmp-* files left by a crash
- staged copies left in storage by a crash during a cross-device move
"""

import asyncio
import errno
import hashlib
import json
import logging
import os
import shutil
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncIterator, Callable

from pythowncloud.config import settings

logger = logging.getLogger(__name__)

_CLEANUP_INTERVAL_SECONDS = 3600


def new_temp_path() -> Path:
    """Return a unique temp path in the upload staging dir (.uploads by default).

    The staging dir may live on a different filesystem from storage_path
    (POC_TUS_UPLOAD_DIR), so completed uploads must go through
    finalize_upload() rather than a bare os.replace().
    """
    uploads_dir = settings.tus_upload_path
    uploads_dir.mkdir(parents=True, exist_ok=True)
    return uploads_dir / f"tmp-{uuid.uuid4().hex}"


class LocalStagedFile:
    """A temp file in the staging dir, hashed as it is written."""

    def __init__(
        self, path: Path, *, sha256: bool = True, on_write: Callable[[], None] | None = None
    ) -> None:
        self.path = path
        self._on_write = on_write
        self.size = 0
        self._md5 = hashlib.md5()
        # Optional: SHA256 is costly on the Pi 3 CPU and parts often don't need it
        self._sha256 = hashlib.sha256() if sha256 else None
        self._file = open(path, "wb")

    @property
    def sha256(self) -> str | None:
        return self._sha256.hexdigest() if self._sha256 is not None else None

    @property
    def md5(self) -> str:
        return self._md5.hexdigest()

    def write_sync(self, chunk: bytes) -> None:
        self._file.write(chunk)
        self._md5.update(chunk)
        if self._sha256 is not None:
            self._sha256.update(chunk)
        self.size += len(chunk)

    async def write(self, chunk: bytes) -> None:
        if self._on_write is not None:
            self._on_write()
        # Disk write and hashing off the event loop (slow USB 2.0 / SD storage, Pi CPU)
        await asyncio.to_thread(self.write_sync, chunk)

    def close(self) -> None:
        """Flush to disk; call it before the file is moved."""
        self._file.close()


class LocalStaging:
    """The Staging port on the upload staging dir.

    on_write, if given, is called when a staged file opens and before each
    write: the server marks its upload clock with it, so background thumbnails
    wait while any upload is still arriving.
    """

    def __init__(self, on_write: Callable[[], None] | None = None) -> None:
        self._on_write = on_write

    @asynccontextmanager
    async def open(self, *, sha256: bool = True) -> AsyncIterator[LocalStagedFile]:
        if self._on_write is not None:
            self._on_write()
        staged = LocalStagedFile(new_temp_path(), sha256=sha256, on_write=self._on_write)
        try:
            yield staged
        finally:
            # No-op after a successful move; removes the partial file on any failure
            try:
                staged.close()
            finally:
                staged.path.unlink(missing_ok=True)


# Prefix of the staged copy that finalize_upload() writes next to the target
# on a cross-device move. The leading dot keeps it out of the scanner and of
# filesystem listings while the copy is in flight.
STAGED_PREFIX = ".poc-staging-"

# Marker files in the staging dir that record where each in-flight staged
# copy lives, so a copy orphaned by a crash or power cut can be found and
# removed by the periodic cleanup without walking the whole storage tree.
_STAGED_MARKER_PREFIX = "staged-"


def finalize_upload(temp_file: Path, target: Path) -> None:
    """Move a completed upload from the staging dir to its final location.

    Blocking: call it through finalize_upload_async() from async code.

    Same filesystem (the default): os.replace(), atomic.

    Cross-device (POC_TUS_UPLOAD_DIR on different storage): os.replace()
    fails with EXDEV, so fall back to copying into a hidden staged file
    inside the destination directory, fsync it, then os.replace() it into
    place: a half-copied file never appears under its final name. A marker
    in the staging dir records the staged file until the move is done, so
    the periodic cleanup can remove it if the process dies mid-copy. On any
    failure the staged copy is removed and the exception propagates;
    callers clean up the staging file.
    """
    try:
        os.replace(temp_file, target)
        return
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise

    st = temp_file.stat()
    token = uuid.uuid4().hex
    staged = target.with_name(STAGED_PREFIX + token)
    # The temp file lives in the staging dir, which the periodic cleanup scans
    marker = temp_file.parent / (_STAGED_MARKER_PREFIX + token)
    marker.write_text(str(staged))
    try:
        with open(temp_file, "rb") as src, open(staged, "wb") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        # Preserve the staging file's timestamps so DB metadata stays consistent
        os.utime(staged, (st.st_atime, st.st_mtime))
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
    temp_file.unlink(missing_ok=True)


async def finalize_upload_async(temp_file: Path, target: Path) -> None:
    """finalize_upload() in a worker thread.

    A cross-device move copies and fsyncs the whole file, which can take tens
    of seconds for a large upload on a USB disk; running it on the event loop
    would stall every other request until it finished.
    """
    await asyncio.to_thread(finalize_upload, temp_file, target)


def _remove_orphaned_staged_copy(marker: Path) -> None:
    """Remove the staged copy a stale marker points at, then the marker."""
    staged = Path(marker.read_text().strip())
    storage = Path(settings.storage_path).resolve()
    # Only ever delete our own staged files inside storage
    if staged.name.startswith(STAGED_PREFIX) and staged.resolve().is_relative_to(storage):
        staged.unlink(missing_ok=True)
        logger.info("Cleaned up orphaned staged copy %s", staged)
    else:
        logger.warning("Ignoring staged marker %s pointing at %s", marker.name, staged)
    marker.unlink(missing_ok=True)


def _cleanup_sync() -> None:
    """Blocking cleanup work: call through asyncio.to_thread."""
    uploads_dir = settings.tus_upload_path
    if not uploads_dir.exists():
        return

    cutoff = datetime.now(tz=timezone.utc) - timedelta(hours=settings.tus_max_age_hours)

    for meta_file in uploads_dir.glob("s3-*.meta"):
        try:
            with open(meta_file) as f:
                meta = json.load(f)
            created_at = datetime.fromisoformat(meta["created_at"].replace("Z", "+00:00"))
            if created_at < cutoff:
                # Delete all .part.N files for this upload
                for part_file in uploads_dir.glob(meta_file.stem + ".part.*"):
                    part_file.unlink(missing_ok=True)
                # Clean up the metadata file itself
                meta_file.unlink(missing_ok=True)
                logger.info("Cleaned up abandoned S3 upload %s", meta.get("upload_id", "unknown"))
        except Exception:
            logger.warning("Failed to process %s during cleanup", meta_file, exc_info=True)

    # Nothing can complete these: the upload has no .meta, or the writer is gone
    live_uploads = {meta_file.stem for meta_file in uploads_dir.glob("s3-*.meta")}
    leftovers = [
        part_file for part_file in uploads_dir.glob("s3-*.part.*")
        if part_file.name.split(".part.")[0] not in live_uploads
    ]
    leftovers.extend(uploads_dir.glob("tmp-*"))

    for leftover in leftovers:
        try:
            if leftover.stat().st_mtime < cutoff.timestamp():
                leftover.unlink(missing_ok=True)
                logger.info("Cleaned up leftover upload file %s", leftover.name)
        except OSError:
            logger.warning("Failed to remove %s during cleanup", leftover, exc_info=True)

    # Staged copies orphaned by a crash during a cross-device finalize_upload()
    for marker in uploads_dir.glob(_STAGED_MARKER_PREFIX + "*"):
        try:
            if marker.stat().st_mtime < cutoff.timestamp():
                _remove_orphaned_staged_copy(marker)
        except OSError:
            logger.warning("Failed to process %s during cleanup", marker, exc_info=True)


async def cleanup_abandoned_uploads() -> None:
    """Clean up abandoned uploads older than tus_max_age_hours."""
    await asyncio.to_thread(_cleanup_sync)


async def periodic_upload_cleanup(exclusive=None) -> None:
    """Run cleanup at startup and then hourly, for as long as the app is up.

    exclusive(name) is a context manager that yields whether this process got
    the job; with several workers only one of them cleans at a time.
    """
    while True:
        try:
            if exclusive is None:
                await cleanup_abandoned_uploads()
            else:
                with exclusive("upload-cleanup") as mine:
                    if mine:
                        await cleanup_abandoned_uploads()
        except Exception:
            logger.warning("Upload cleanup failed", exc_info=True)
        await asyncio.sleep(_CLEANUP_INTERVAL_SECONDS)
