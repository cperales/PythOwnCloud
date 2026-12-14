"""
Decode S3 ``aws-chunked`` request bodies (issue #46).

aws CLI v2 and other SDKs upload with ``x-amz-content-sha256: STREAMING-*``
(and ``Content-Encoding: aws-chunked``). The body is then framed as::

    <hex size>[;chunk-signature=<sig>]\\r\\n<data>\\r\\n
    ...
    0[;chunk-signature=<sig>]\\r\\n
    [<trailer name>:<value>\\r\\n ...]
    \\r\\n

``AwsChunkedDecoder`` strips that framing while the body streams and collects
the trailers. Chunk signatures are dropped without being checked: the seed
signature is checked by ``s3_auth.verify_s3_auth``, and an unchecked body is
no weaker than the ``UNSIGNED-PAYLOAD`` uploads already accepted.

Trailer checksums are checked when the standard library can compute them
(crc32, sha1, sha256); crc32c and crc64nvme (the aws CLI default) are accepted
unchecked.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import re
import zlib
from typing import AsyncIterable, AsyncIterator, Mapping

logger = logging.getLogger(__name__)

# The STREAMING-* payload values whose framing this module decodes
SUPPORTED = frozenset({
    "STREAMING-UNSIGNED-PAYLOAD-TRAILER",
    "STREAMING-AWS4-HMAC-SHA256-PAYLOAD",
    "STREAMING-AWS4-HMAC-SHA256-PAYLOAD-TRAILER",
})

# chunked_mode results
PLAIN = "plain"
CHUNKED = "chunked"
UNSUPPORTED = "unsupported"

# Caps on what is buffered while looking for a line end, so a hostile client
# can't grow the buffer without limit
MAX_LINE_BYTES = 8 * 1024
MAX_TRAILER_BYTES = 16 * 1024

_HEX_SIZE = re.compile(rb"[0-9a-fA-F]{1,16}")

CRC32 = "x-amz-checksum-crc32"
SHA1 = "x-amz-checksum-sha1"
SHA256 = "x-amz-checksum-sha256"
_CHECKSUM_PREFIX = "x-amz-checksum-"


class ChunkedBodyError(Exception):
    """The aws-chunked body is malformed or truncated; code is the S3 error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def chunked_mode(headers: Mapping[str, str]) -> str:
    """PLAIN, CHUNKED (decode with AwsChunkedDecoder) or UNSUPPORTED (refuse with 501)."""
    payload = headers.get("x-amz-content-sha256", "")
    if payload.startswith("STREAMING-"):
        return CHUNKED if payload in SUPPORTED else UNSUPPORTED
    encodings = {e.strip().lower() for e in headers.get("content-encoding", "").split(",")}
    return CHUNKED if "aws-chunked" in encodings else PLAIN


def announced_trailers(headers: Mapping[str, str]) -> frozenset[str]:
    """The trailer names listed in x-amz-trailer, lower-cased."""
    return frozenset(
        name.strip().lower() for name in headers.get("x-amz-trailer", "").split(",") if name.strip()
    )


class AwsChunkedDecoder:
    """Strip the aws-chunked framing from a body stream.

    Iterate ``chunks()`` for the data. Afterwards ``raw_size`` is the framed
    size (what Content-Length counts), ``decoded_size`` the data size, and
    ``trailers`` the trailer headers (lower-cased names).
    """

    def __init__(self, stream: AsyncIterable[bytes], *, announced: frozenset[str] = frozenset()) -> None:
        self._stream = stream
        self.announced = announced
        self.raw_size = 0
        self.decoded_size = 0
        self.trailers: dict[str, str] = {}
        # Only pay for the checksums the client said it will send
        self._crc32: int | None = 0 if CRC32 in announced else None
        self._sha1 = hashlib.sha1() if SHA1 in announced else None

    @property
    def wants_sha256(self) -> bool:
        """True when a sha256 trailer is announced: the body's SHA-256 must be computed."""
        return SHA256 in self.announced

    async def chunks(self) -> AsyncIterator[bytes]:
        buf = bytearray()
        state = "size"  # size → data → data_end → size ... → trailers → done
        remaining = 0
        trailer_bytes = 0
        async for piece in self._stream:
            if not piece:
                continue
            self.raw_size += len(piece)
            if state == "done":
                raise ChunkedBodyError("InvalidRequest", "Unexpected bytes after the final chunk")
            buf += piece
            while buf:
                if state == "size":
                    line = _take_line(buf, "chunk size line")
                    if line is None:
                        break
                    size = line.split(b";", 1)[0].strip()
                    if not _HEX_SIZE.fullmatch(size):
                        raise ChunkedBodyError("InvalidRequest", "Invalid aws-chunked chunk size")
                    remaining = int(size, 16)
                    state = "data" if remaining else "trailers"
                elif state == "data":
                    take = min(remaining, len(buf))
                    with memoryview(buf) as view:
                        data = bytes(view[:take])
                    del buf[:take]
                    remaining -= take
                    self._consume(data)
                    yield data
                    if not remaining:
                        state = "data_end"
                elif state == "data_end":
                    if len(buf) < 2:
                        break
                    if buf[:2] != b"\r\n":
                        raise ChunkedBodyError("InvalidRequest", "Missing CRLF after an aws-chunked chunk")
                    del buf[:2]
                    state = "size"
                elif state == "trailers":
                    line = _take_line(buf, "trailer")
                    if line is None:
                        break
                    if not line:
                        state = "done"
                        continue
                    trailer_bytes += len(line)
                    if trailer_bytes > MAX_TRAILER_BYTES:
                        raise ChunkedBodyError("InvalidRequest", "aws-chunked trailers are too large")
                    name, sep, value = line.partition(b":")
                    if not sep:
                        raise ChunkedBodyError("InvalidRequest", "Malformed aws-chunked trailer")
                    self.trailers[name.decode("latin-1").strip().lower()] = value.decode("latin-1").strip()
                else:  # done
                    raise ChunkedBodyError("InvalidRequest", "Unexpected bytes after the final chunk")

        # Some clients end the body without the blank line after the trailers
        if not (state == "done" or (state == "trailers" and not buf)):
            raise ChunkedBodyError("IncompleteBody", "The aws-chunked body ended before its final chunk")

    def _consume(self, data: bytes) -> None:
        self.decoded_size += len(data)
        if self._crc32 is not None:
            self._crc32 = zlib.crc32(data, self._crc32)
        if self._sha1 is not None:
            self._sha1.update(data)

    def checksum_error(self, sha256_hex: str | None) -> tuple[str, str] | None:
        """Check the trailer checksums against the decoded body.

        sha256_hex is the body's SHA-256 (from the staged file), needed when
        wants_sha256. Returns an (S3 error code, message) pair, or None.
        """
        missing = sorted(self.announced - self.trailers.keys())
        if missing:
            return "InvalidRequest", f"The trailer {missing[0]} was announced but not sent"
        for name, value in self.trailers.items():
            if not name.startswith(_CHECKSUM_PREFIX):
                continue
            if name not in self.announced:
                return "InvalidRequest", f"The trailer {name} was not announced in x-amz-trailer"
            if name == CRC32:
                computed = (self._crc32 or 0).to_bytes(4, "big")
            elif name == SHA1:
                computed = self._sha1.digest()
            elif name == SHA256:
                if sha256_hex is None:
                    logger.error("SHA-256 not computed despite an x-amz-checksum-sha256 trailer")
                    return "InternalError", "Payload SHA-256 was not computed"
                computed = bytes.fromhex(sha256_hex)
            else:
                # crc32c, crc64nvme: not in the standard library
                logger.debug("Trailer %s accepted unchecked", name)
                continue
            try:
                declared = base64.b64decode(value, validate=True)
            except (binascii.Error, ValueError):
                declared = b""
            if declared != computed:
                logger.warning(
                    "%s mismatch: declared=%s, computed=%s",
                    name, value, base64.b64encode(computed).decode(),
                )
                return "BadDigest", f"The {name} you specified did not match the calculated checksum."
        return None


def _take_line(buf: bytearray, what: str) -> bytes | None:
    """Remove and return the first CRLF-terminated line of buf (without CRLF), or None if incomplete."""
    end = buf.find(b"\r\n", 0, MAX_LINE_BYTES + 2)
    if end < 0:
        if len(buf) > MAX_LINE_BYTES:
            raise ChunkedBodyError("InvalidRequest", f"aws-chunked {what} is too long")
        return None
    line = bytes(buf[:end])
    del buf[:end + 2]
    return line
