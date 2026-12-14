"""Upload a file, the same way for every protocol.

In three steps, so each protocol can put its own rules between them:
``check_target`` before the body is read, ``receive`` into a staged file,
then ``store`` once the protocol has verified what arrived.
"""
from __future__ import annotations

import logging
import posixpath
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import AsyncContextManager, AsyncIterable

from pythowncloud.application.validators import normalize_path, parent_of
from pythowncloud.domain.entities import StoredFile
from pythowncloud.domain.events import FileStored
from pythowncloud.domain.exceptions import IsAFolder, NotAFolder, RootNotAllowed, TooLarge
from pythowncloud.domain.repositories import (
    BlobStore,
    EventPublisher,
    FileIndex,
    StagedFile,
    Staging,
)

logger = logging.getLogger(__name__)


# Bytes gathered before one write (and hash) in a worker thread
DEFAULT_BUFFER_BYTES = 1024 * 1024


@dataclass(frozen=True, slots=True)
class Target:
    """Where an upload goes: the path, and the size of the file it would replace."""

    path: str
    replaces: int | None


class UploadService:
    def __init__(
        self,
        index: FileIndex,
        blobs: BlobStore,
        staging: Staging,
        events: EventPublisher,
        *,
        buffer_bytes: int = DEFAULT_BUFFER_BYTES,
    ) -> None:
        self.index = index
        self.blobs = blobs
        self.staging = staging
        self.events = events
        self.buffer_bytes = buffer_bytes

    async def check_target(self, path: str) -> Target:
        """Where a file uploaded to path goes.

        Raises InvalidPath for the root or a path outside storage, IsAFolder
        when a folder is there, NotAFolder when a file is where a parent
        folder should be.
        """
        rel = self.blobs.canonical(normalize_path(path, allow_root=False))
        if rel == "":
            raise RootNotAllowed(path, "Operation on the storage root is not allowed")
        stat = await self.blobs.stat(rel)
        if stat is not None:
            if stat.is_dir:
                raise IsAFolder(rel)
            return Target(rel, replaces=stat.size)
        parent = parent_of(rel)
        while parent:
            parent_stat = await self.blobs.stat(parent)
            if parent_stat is not None:
                if not parent_stat.is_dir:
                    raise NotAFolder(parent)
                break
            parent = parent_of(parent)
        return Target(rel, replaces=None)

    def staged(self, *, sha256: bool = True) -> AsyncContextManager[StagedFile]:
        """A staged file to receive into; removed on exit unless it was stored."""
        return self.staging.open(sha256=sha256)

    async def receive(
        self, staged: StagedFile, chunks: AsyncIterable[bytes], *, max_bytes: int | None = None
    ) -> None:
        """Write the body into staged. Raises TooLarge once it passes max_bytes;
        whatever chunks raises (a client gone away) comes through.

        Chunks are gathered into writes of at least buffer_bytes: each write
        is one hand-off to a worker thread (disk write and hashing), which
        costs more than hashing a small chunk (issue #15).
        """
        buf = bytearray()
        received = writes = 0
        async for chunk in chunks:
            if not chunk:
                continue  # the empty last chunk of a request body
            received += 1
            if max_bytes is not None and staged.size + len(buf) + len(chunk) > max_bytes:
                raise TooLarge("", "Upload exceeds the maximum size")
            buf += chunk
            if len(buf) >= self.buffer_bytes:
                await staged.write(bytes(buf))
                buf.clear()
                writes += 1
        if buf:
            await staged.write(bytes(buf))
            writes += 1
        logger.debug(
            "Received %d bytes in %d chunks, %d writes", staged.size, received, writes
        )

    async def store(self, staged: StagedFile, path: str, *, md5: str | None = None) -> StoredFile:
        """Put a received file at path, index it and publish FileStored.

        md5 overrides the indexed MD5 (the S3 multipart ETag). Errors as for
        check_target. An index failure is logged and left for the next scan.
        """
        rel = (await self.check_target(path)).path
        await self.blobs.put(staged, rel)
        stat = await self.blobs.stat(rel)
        entry = StoredFile(
            path=rel,
            name=posixpath.basename(rel),
            size=staged.size,
            modified_at=stat.modified_at if stat else datetime.now(tz=timezone.utc),
            checksum=staged.sha256 or "",
            md5=md5 or staged.md5,
            extension=posixpath.splitext(rel)[1].lstrip(".").lower() or None,
        )
        try:
            await self.index.upsert(entry)
        except Exception:
            logger.warning("Index upsert of %s failed; the next scan repairs it", rel, exc_info=True)
        await self.events.publish(FileStored(rel))
        return entry
