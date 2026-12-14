"""Path rules shared by every protocol."""
import posixpath

from pythowncloud.domain.exceptions import InvalidPath, RootNotAllowed


def normalize_path(user_path: str, *, allow_root: bool = True) -> str:
    """Turn a user-supplied path into a storage-relative one.

    Leading and trailing slashes are dropped and ``.``/``..`` are resolved, so
    ``""``, ``"/"``, ``"."`` and ``"d/.."`` all become ``""`` (the root).
    Raises InvalidPath when the path climbs above the root, or names the root
    while ``allow_root`` is False (pass that wherever the target gets deleted,
    moved or overwritten).

    Works on the string only: symlinks are the blob store's concern.
    """
    normalized = posixpath.normpath(user_path.lstrip("/") or ".")
    if normalized == ".." or normalized.startswith("../"):
        raise InvalidPath(user_path, "Path traversal denied")
    if normalized == ".":
        normalized = ""
    if not allow_root and normalized == "":
        raise RootNotAllowed(user_path, "Operation on the storage root is not allowed")
    return normalized


def is_inside(path: str, folder: str) -> bool:
    """Whether a normalized path is strictly under a normalized folder."""
    return folder == "" and path != "" or path.startswith(folder + "/")


def parent_of(path: str) -> str:
    """The parent folder of a normalized path ("" for top-level entries and the root)."""
    return posixpath.dirname(path)
