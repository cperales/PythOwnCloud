"""BlobStore adapter for a folder on the local disk."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

from pythowncloud.domain.exceptions import InvalidPath
from pythowncloud.domain.repositories import BlobStat
from pythowncloud.infrastructure.repositories.local_staging import (
    LocalStagedFile,
    finalize_upload_async,
)

logger = logging.getLogger(__name__)


def _stat_of(path: Path) -> BlobStat:
    st = path.stat()
    return BlobStat(
        is_dir=path.is_dir(),
        size=st.st_size,
        modified_at=datetime.fromtimestamp(st.st_mtime, tz=timezone.utc),
    )


class LocalDiskBlobStore:
    """Files under a root folder.

    ``root`` is a callable so the folder is read on every call: tests point
    the settings at a new temp folder after the app is built.
    """

    def __init__(self, root: Callable[[], Path]) -> None:
        self._root = root

    @property
    def root_name(self) -> str:
        return self._root().name or "root"

    def resolve(self, path: str) -> Path:
        """The absolute path of a storage-relative one. Raises InvalidPath when a
        symlink leads outside the root."""
        root = self._root().resolve()
        try:
            full = (root / path).resolve()
        except (OSError, RuntimeError):  # symlink loop
            return root / path
        if not full.is_relative_to(root):
            raise InvalidPath(path, "Path traversal denied")
        return full

    async def stat(self, path: str) -> BlobStat | None:
        full = self.resolve(path)
        try:
            return _stat_of(full)
        except OSError:
            # Missing, unreadable, name too long, symlink loop: as Path.exists() saw it, not there
            return None

    def iter_dir(self, path: str) -> Iterator[tuple[str, BlobStat]]:
        for child in sorted(self.resolve(path).iterdir()):
            if child.name.startswith("."):
                continue
            try:
                yield child.name, _stat_of(child)
            except (PermissionError, FileNotFoundError):
                continue

    def walk(self) -> Iterator[str]:
        root = self._root().resolve()
        pending = [""]
        while pending:
            folder = pending.pop()
            try:
                with os.scandir(root / folder) as scan:
                    children = list(scan)
            except OSError as e:
                if not folder:
                    raise  # no storage at all: nothing must be taken for deleted
                logger.warning("Cannot list %s: %s", root / folder, e)
                continue
            for child in children:
                if child.name.startswith("."):
                    continue
                path = f"{folder}/{child.name}" if folder else child.name
                if child.is_symlink():
                    try:
                        self.resolve(path)
                    except InvalidPath:
                        continue
                    if not os.path.exists(child.path):
                        continue  # dangling
                elif child.is_dir(follow_symlinks=False):
                    pending.append(path)
                yield path

    def canonical(self, path: str) -> str:
        rel = self.resolve(path).relative_to(self._root().resolve()).as_posix()
        return "" if rel == "." else rel

    # Changes. Every blocking call runs in a worker thread, so a large delete,
    # move or copy on a slow USB disk doesn't stall the other requests.

    async def delete(self, path: str) -> None:
        full = self.resolve(path)
        if full.is_dir() and not full.is_symlink():
            await asyncio.to_thread(shutil.rmtree, full)
        else:
            full.unlink(missing_ok=True)

    async def make_folder(self, path: str, parents: bool) -> None:
        self.resolve(path).mkdir(parents=parents, exist_ok=True)

    async def move(self, source: str, dest: str) -> None:
        src, dst = self.resolve(source), self.resolve(dest)
        dst.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(shutil.move, str(src), str(dst))

    async def copy(self, source: str, dest: str) -> None:
        src, dst = self.resolve(source), self.resolve(dest)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            await asyncio.to_thread(shutil.copytree, src, dst)
        else:
            await asyncio.to_thread(_copy_file_replacing, src, dst)

    async def same(self, a: str, b: str) -> bool:
        try:
            return os.path.samefile(self.resolve(a), self.resolve(b))
        except OSError:
            return False

    async def hash(self, path: str) -> tuple[str, str]:
        return await asyncio.to_thread(_hash_file, self.resolve(path))

    async def set_modified(self, path: str, modified_at: datetime) -> None:
        ts = modified_at.timestamp()
        os.utime(self.resolve(path), (ts, ts))

    async def put(self, staged: LocalStagedFile, path: str) -> None:
        full = self.resolve(path)
        await asyncio.to_thread(staged.close)
        full.parent.mkdir(parents=True, exist_ok=True)
        # Atomic on the same filesystem, a staged copy when staging is elsewhere
        await finalize_upload_async(staged.path, full)


def _copy_file_replacing(src: Path, dst: Path) -> None:
    """copy2 through a hidden sibling, then one rename: an existing dst is only
    replaced by a complete copy."""
    temp = dst.with_name(f".poc-copy-{os.getpid()}-{id(dst)}-{dst.name}")
    try:
        shutil.copy2(src, temp)
        os.replace(temp, dst)
    finally:
        temp.unlink(missing_ok=True)


def _hash_file(path: Path) -> tuple[str, str]:
    sha256, md5 = hashlib.sha256(), hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            sha256.update(chunk)
            md5.update(chunk)
    return sha256.hexdigest(), md5.hexdigest()
