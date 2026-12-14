"""BlobStore adapter for a folder on the local disk."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

from pythowncloud.domain.exceptions import InvalidPath
from pythowncloud.domain.repositories import BlobStat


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
