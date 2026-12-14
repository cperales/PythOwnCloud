"""MultipartStore adapter: parts and metadata as files in the upload staging dir.

``<id>.meta`` (JSON) and ``<id>.part.<n>``. The periodic cleanup in
local_staging removes uploads that were never completed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator

from pythowncloud.config import settings
from pythowncloud.domain.exceptions import NoSuchUpload
from pythowncloud.domain.repositories import UploadedPart
from pythowncloud.infrastructure.repositories.local_staging import (
    LocalStagedFile,
    LocalStaging,
    new_temp_path,
)

logger = logging.getLogger(__name__)

# The ids create() makes. Anything else must never reach a file name.
_UPLOAD_ID = re.compile(r"s3-[0-9a-f]{32}")

# Buffer for assembling parts (8 KiB reads were needlessly slow on USB 2.0)
_CONCAT_BUFFER_SIZE = 1024 * 1024


def _write_meta(meta_file: Path, meta: dict) -> None:
    """Replace the metadata in one step: a crash must not leave half a file,
    which would strand the upload and its parts."""
    temp = new_temp_path()
    try:
        temp.write_text(json.dumps(meta))
        os.replace(temp, meta_file)
    finally:
        temp.unlink(missing_ok=True)


def _concat(part_files: list[Path], staged: LocalStagedFile) -> None:
    """Blocking I/O and hashing: call through asyncio.to_thread."""
    for part_file in part_files:
        with open(part_file, "rb") as f:
            while chunk := f.read(_CONCAT_BUFFER_SIZE):
                staged.write_sync(chunk)


class LocalMultipartStore:
    def __init__(self, lock=None) -> None:
        # Per upload, so concurrent parts don't overwrite each other's metadata.
        # With several workers, lock (a FileMutex) covers every upload in every worker.
        self._shared_lock = lock
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, upload_id: str):
        if self._shared_lock is not None:
            return self._shared_lock
        return self._locks.setdefault(upload_id, asyncio.Lock())

    def _meta_file(self, upload_id: str) -> Path | None:
        """The metadata file of an upload in progress, or None."""
        if not _UPLOAD_ID.fullmatch(upload_id):
            return None
        meta_file = settings.tus_upload_path / f"{upload_id}.meta"
        return meta_file if meta_file.exists() else None

    def _part_file(self, upload_id: str, number: int) -> Path:
        return settings.tus_upload_path / f"{upload_id}.part.{number}"

    async def create(self, key: str) -> str:
        upload_id = f"s3-{uuid.uuid4().hex}"
        uploads_dir = settings.tus_upload_path
        uploads_dir.mkdir(parents=True, exist_ok=True)
        meta = {
            "upload_id": upload_id,
            "bucket": "storage",
            "key": key,
            "created_at": datetime.now(tz=timezone.utc).isoformat(),
            "parts": {},
        }
        _write_meta(uploads_dir / f"{upload_id}.meta", meta)
        return upload_id

    async def parts(self, upload_id: str) -> dict[int, UploadedPart] | None:
        meta_file = self._meta_file(upload_id)
        if meta_file is None:
            return None
        meta = json.loads(meta_file.read_text())
        return {
            int(number): UploadedPart(size=part["size"], md5=part["etag"].strip('"'))
            for number, part in meta["parts"].items()
        }

    async def save_part(self, upload_id: str, number: int, staged: LocalStagedFile) -> None:
        await asyncio.to_thread(staged.close)
        async with self._lock(upload_id):
            meta_file = self._meta_file(upload_id)
            if meta_file is None:  # aborted while the part was arriving
                raise NoSuchUpload(upload_id)
            os.replace(staged.path, self._part_file(upload_id, number))
            meta = json.loads(meta_file.read_text())
            meta["parts"][str(number)] = {"size": staged.size, "etag": f'"{staged.md5}"'}
            _write_meta(meta_file, meta)

    async def part_size(self, upload_id: str, number: int) -> int | None:
        try:
            return self._part_file(upload_id, number).stat().st_size
        except FileNotFoundError:
            return None

    @asynccontextmanager
    async def assemble(self, upload_id: str, numbers: list[int]) -> AsyncIterator[LocalStagedFile]:
        part_files = [self._part_file(upload_id, number) for number in numbers]
        async with LocalStaging().open() as staged:
            # Assembling can move GBs over USB 2.0: keep it off the event loop
            await asyncio.to_thread(_concat, part_files, staged)
            yield staged

    async def discard(self, upload_id: str) -> None:
        if not _UPLOAD_ID.fullmatch(upload_id):
            return
        uploads_dir = settings.tus_upload_path
        async with self._lock(upload_id):
            for part_file in uploads_dir.glob(f"{upload_id}.part.*"):
                part_file.unlink(missing_ok=True)
            (uploads_dir / f"{upload_id}.meta").unlink(missing_ok=True)
        self._locks.pop(upload_id, None)
