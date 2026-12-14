"""Errors raised by the domain and application layers.

Handlers turn them into their protocol's own responses (JSON, S3 XML, WebDAV).
"""


class StorageError(Exception):
    """Base class for storage errors. ``path`` is the storage-relative path."""

    def __init__(self, path: str, message: str = "") -> None:
        super().__init__(message or path)
        self.path = path


class NotFound(StorageError):
    """Nothing exists at the path."""


class NotAFolder(StorageError):
    """The path exists but is a file, where a folder was expected."""


class AlreadyExists(StorageError):
    """Something already exists at the path."""


class InvalidPath(StorageError):
    """The path escapes the storage root, or names the root where that is not allowed."""


class IsAFolder(StorageError):
    """The path is a folder, where a file was expected."""


class RootNotAllowed(InvalidPath):
    """The path names the storage root, where the operation would delete, move or overwrite it."""


class TooLarge(StorageError):
    """The upload is bigger than the limit."""


class NoSuchUpload(StorageError):
    """No multipart upload with this id is in progress. ``path`` is the id."""


class InvalidUploadPart(StorageError):
    """A multipart upload cannot be completed with the parts it was given.

    ``reason`` is "empty" (no parts listed), "missing" (part never uploaded),
    "etag" (its ETag differs), "file_missing" or "size" (the stored part is
    gone or has another size) or "assembled" (the joined file has the wrong size).
    """

    def __init__(
        self, path: str, reason: str, number: int = 0, expected: int = 0, actual: int = 0
    ) -> None:
        super().__init__(path, f"{reason} (part {number})")
        self.reason = reason
        self.number = number
        self.expected = expected
        self.actual = actual
