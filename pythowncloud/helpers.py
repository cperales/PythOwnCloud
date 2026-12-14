"""Shared helpers: path safety, checksum, breadcrumbs."""
import hashlib
import logging
from pathlib import Path

from fastapi import HTTPException

from pythowncloud.config import settings

logger = logging.getLogger(__name__)


def get_storage() -> Path:
    """Return the storage path (allows tests to override via settings)."""
    return Path(settings.storage_path)


def safe_path(user_path: str, *, allow_root: bool = True) -> Path:
    """Resolve a user-provided path against STORAGE root, blocking traversal.

    Pass allow_root=False wherever the target gets deleted, moved or overwritten:
    "", ".", "/" and "dir/.." all resolve to the storage root itself.
    """
    storage = get_storage().resolve()
    cleaned = Path(user_path.lstrip("/"))
    full = (storage / cleaned).resolve()
    if not full.is_relative_to(storage):
        raise HTTPException(status_code=403, detail="Path traversal denied")
    if not allow_root and full == storage:
        raise HTTPException(status_code=403, detail="Operation on the storage root is not allowed")
    return full


def declared_content_length(headers) -> int | None:
    """Return the request's Content-Length as an int, or None when the header is absent.

    Raises ValueError when the header is present but is not a non-negative integer
    (e.g. a comma-joined "10, 10" passed through by a proxy).
    """
    cl = headers.get("content-length")
    if cl is None:
        return None
    cl = cl.strip()
    if not cl.isdigit():
        raise ValueError(f"Invalid Content-Length: {cl!r}")
    return int(cl)


def file_checksum(filepath: Path, algo: str = "sha256") -> str:
    h = hashlib.new(algo)
    with open(filepath, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def _build_breadcrumbs(path: str) -> list[dict]:
    crumbs = [{"label": "root", "url": "/browse/"}]
    if not path:
        return crumbs
    parts = Path(path).parts
    for i, part in enumerate(parts):
        url = "/browse/" + "/".join(parts[: i + 1]) + "/"
        crumbs.append({"label": part, "url": url})
    return crumbs


def _parent_url(path: str) -> str:
    if not path:
        return "/browse/"
    parent = str(Path(path).parent)
    if parent == ".":
        return "/browse/"
    return f"/browse/{parent}/"
