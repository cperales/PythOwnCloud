"""
Tests for S3 upload handling: correctness of hashing/assembly (PutObject,
UploadPart, CompleteMultipartUpload) and the concurrent-upload cap.
"""

import asyncio
import base64
import hashlib
import hmac
import os
import re
from datetime import datetime, timezone
from urllib.parse import quote

import pytest

from pythowncloud.infrastructure.coordination import LocalSlots
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect, Request

import pythowncloud.infrastructure.handlers.s3 as s3
from pythowncloud.config import settings

S3_ACCESS_KEY = "test-access-key"
S3_SECRET_KEY = "test-secret-key"


# ─── Fixtures / helpers ────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def storage(tmp_path_factory):
    """Point the app at a temp directory with S3 credentials; restore afterwards."""
    path = tmp_path_factory.mktemp("s3-uploads")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "storage_path", str(path))
        mp.setattr(settings, "s3_access_key", S3_ACCESS_KEY)
        mp.setattr(settings, "s3_secret_key", S3_SECRET_KEY)
        yield path


@pytest.fixture(scope="module")
def client(storage):
    import pythowncloud.main as main
    return TestClient(main.app)


def _sign(method: str, path: str, params=(), payload_hash: str = "UNSIGNED-PAYLOAD"):
    """Sign an S3 request (SigV4, UNSIGNED-PAYLOAD by default). Returns (url, headers)."""
    now = datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = amz_date[:8]
    region, service = "us-east-1", "s3"
    scope = f"{date_stamp}/{region}/{service}/aws4_request"

    query = "&".join(
        f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in sorted(params)
    )
    canonical_request = (
        f"{method}\n{path}\n{query}\n"
        f"host:testserver\nx-amz-date:{amz_date}\n\n"
        f"host;x-amz-date\n{payload_hash}"
    )
    string_to_sign = (
        f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n"
        f"{hashlib.sha256(canonical_request.encode()).hexdigest()}"
    )

    key = f"AWS4{S3_SECRET_KEY}".encode()
    for part in (date_stamp, region, service, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()

    headers = {
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={S3_ACCESS_KEY}/{scope}, "
            f"SignedHeaders=host;x-amz-date, Signature={signature}"
        ),
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
    }
    return (f"{path}?{query}" if query else path), headers


def _put(client, path, body, params=()):
    url, headers = _sign("PUT", path, params)
    return client.put(url, content=body, headers=headers)


def _post(client, path, params, body=b""):
    url, headers = _sign("POST", path, params)
    return client.post(url, content=body, headers=headers)


def _initiate(client, key) -> str:
    resp = _post(client, f"/storage/{key}", [("uploads", "")])
    assert resp.status_code == 200
    return re.search(r"<UploadId>([^<]+)</UploadId>", resp.text).group(1)


def _complete_xml(etags: dict[int, str]) -> bytes:
    parts = "".join(
        f"<Part><ETag>{etag}</ETag><PartNumber>{n}</PartNumber></Part>"
        for n, etag in sorted(etags.items())
    )
    return (
        '<CompleteMultipartUpload xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        f"{parts}</CompleteMultipartUpload>"
    ).encode()


# ─── PutObject ─────────────────────────────────────────────────────────────────

class TestPutObject:
    def test_put_stores_body_and_returns_md5_etag(self, client, storage):
        body = os.urandom(3 * 1024 * 1024 + 123)
        resp = _put(client, "/storage/put/roundtrip.bin", body)

        assert resp.status_code == 200
        assert resp.headers["ETag"] == f'"{hashlib.md5(body).hexdigest()}"'
        assert (storage / "put" / "roundtrip.bin").read_bytes() == body

    def test_put_replaces_existing_object(self, client, storage):
        assert _put(client, "/storage/put/replace.bin", b"old").status_code == 200
        assert _put(client, "/storage/put/replace.bin", b"new body").status_code == 200

        assert (storage / "put" / "replace.bin").read_bytes() == b"new body"
        assert not list((storage / ".uploads").glob("tmp-*"))


# ─── Interrupted uploads ───────────────────────────────────────────────────────

class TestInterruptedUpload:
    @pytest.fixture
    def client_disconnects(self, monkeypatch):
        """Every request body yields one chunk, then the client goes away."""
        async def stream(self):
            yield b"partial"
            raise ClientDisconnect()

        monkeypatch.setattr(Request, "stream", stream)

    def test_put_keeps_existing_object(self, client, storage, client_disconnects):
        target = storage / "drop" / "keep.bin"
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(b"already backed up")

        resp = _put(client, "/storage/drop/keep.bin", b"replacement")

        assert resp.status_code == 503
        assert target.read_bytes() == b"already backed up"
        assert not list((storage / ".uploads").glob("tmp-*"))

    def test_put_of_new_key_leaves_nothing(self, client, storage, client_disconnects):
        resp = _put(client, "/storage/drop/new.bin", b"replacement")

        assert resp.status_code == 503
        assert not (storage / "drop" / "new.bin").exists()
        assert not list((storage / ".uploads").glob("tmp-*"))

    def test_oversized_put_keeps_existing_object(self, client, storage, monkeypatch):
        target = storage / "drop" / "big.bin"
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(b"small")
        monkeypatch.setattr(settings, "max_upload_bytes", 4)

        resp = _put(client, "/storage/drop/big.bin", b"too large")

        assert resp.status_code == 400
        assert "EntityTooLarge" in resp.text
        assert target.read_bytes() == b"small"
        assert not list((storage / ".uploads").glob("tmp-*"))

    def test_part_leaves_no_partial_file(self, client, storage, client_disconnects):
        upload_id = _initiate(client, "drop/parts.bin")

        resp = _put(
            client, "/storage/drop/parts.bin", b"replacement",
            [("partNumber", "1"), ("uploadId", upload_id)],
        )

        assert resp.status_code == 503
        assert not (storage / ".uploads" / f"{upload_id}.part.1").exists()


# ─── Multipart ─────────────────────────────────────────────────────────────────

class TestMultipartUpload:
    def _upload_parts(self, client, key, upload_id, bodies):
        etags = {}
        for n, body in enumerate(bodies, start=1):
            resp = _put(
                client, f"/storage/{key}", body,
                [("partNumber", str(n)), ("uploadId", upload_id)],
            )
            assert resp.status_code == 200
            assert resp.headers["ETag"] == f'"{hashlib.md5(body).hexdigest()}"'
            etags[n] = resp.headers["ETag"]
        return etags

    def test_round_trip_assembles_parts(self, client, storage):
        key = "mp/big.bin"
        bodies = [os.urandom(1024 * 1024 + 7), os.urandom(512 * 1024), os.urandom(4321)]
        upload_id = _initiate(client, key)
        etags = self._upload_parts(client, key, upload_id, bodies)

        resp = _post(
            client, f"/storage/{key}", [("uploadId", upload_id)], _complete_xml(etags)
        )

        assembled = b"".join(bodies)
        assert resp.status_code == 200
        assert (storage / key).read_bytes() == assembled
        assert f"{hashlib.md5(assembled).hexdigest()}-3" in resp.text

        # parts, metadata and the temp file are cleaned up
        uploads_dir = storage / ".uploads"
        assert not list(uploads_dir.glob(f"{upload_id}*"))
        assert not list(uploads_dir.glob("tmp-*"))
        assert [p.name for p in (storage / "mp").iterdir() if p.suffix == ".tmp"] == []

    def test_complete_with_missing_part_file_is_400(self, client, storage):
        key = "mp/missing.bin"
        upload_id = _initiate(client, key)
        etags = self._upload_parts(
            client, key, upload_id, [os.urandom(2048), os.urandom(2048)]
        )
        (storage / ".uploads" / f"{upload_id}.part.2").unlink()

        resp = _post(
            client, f"/storage/{key}", [("uploadId", upload_id)], _complete_xml(etags)
        )

        assert resp.status_code == 400
        assert "<Code>InvalidPart</Code>" in resp.text
        assert not (storage / key).exists()
        assert not (storage / "mp" / "missing.bin.tmp").exists()


# ─── Concurrent-upload cap ─────────────────────────────────────────────────────

class TestUploadCap:
    @pytest.fixture
    def no_free_slots(self, client, monkeypatch):
        monkeypatch.setattr(client.app.state.container.coordination, "upload_slots", LocalSlots(0))
        monkeypatch.setattr(settings, "s3_upload_queue_timeout_seconds", 0.1)

    def test_put_object_gets_slow_down_when_full(self, client, storage, no_free_slots):
        resp = _put(client, "/storage/cap/busy.bin", b"payload")

        assert resp.status_code == 503
        assert "<Code>SlowDown</Code>" in resp.text
        assert resp.headers["Retry-After"] == "5"
        assert not (storage / "cap" / "busy.bin").exists()

    def test_upload_part_gets_slow_down_when_full(self, client, storage, monkeypatch):
        upload_id = _initiate(client, "cap/busy-mp.bin")
        monkeypatch.setattr(client.app.state.container.coordination, "upload_slots", LocalSlots(0))
        monkeypatch.setattr(settings, "s3_upload_queue_timeout_seconds", 0.1)

        resp = _put(
            client, "/storage/cap/busy-mp.bin", b"payload",
            [("partNumber", "1"), ("uploadId", upload_id)],
        )

        assert resp.status_code == 503
        assert "<Code>SlowDown</Code>" in resp.text
        assert not (storage / ".uploads" / f"{upload_id}.part.1").exists()

    def test_slot_times_out_when_full(self, monkeypatch):
        slots = LocalSlots(1)
        monkeypatch.setattr(settings, "s3_upload_queue_timeout_seconds", 0.05)

        async def scenario():
            async with s3._upload_slot(slots):
                with pytest.raises(s3.UploadBusy):
                    async with s3._upload_slot(slots):
                        pass
            # first holder released it, so it can be taken again
            async with s3._upload_slot(slots):
                pass

        asyncio.run(scenario())

    def test_slot_released_when_body_raises(self, monkeypatch):
        slots = LocalSlots(1)

        async def scenario():
            with pytest.raises(RuntimeError):
                async with s3._upload_slot(slots):
                    raise RuntimeError("client went away")
            assert not slots.locked()

        asyncio.run(scenario())

    def test_never_exceeds_cap(self, monkeypatch):
        slots = LocalSlots(2)
        monkeypatch.setattr(settings, "s3_upload_queue_timeout_seconds", 5)
        running = peak = 0

        async def upload():
            nonlocal running, peak
            async with s3._upload_slot(slots):
                running += 1
                peak = max(peak, running)
                await asyncio.sleep(0.02)
                running -= 1

        async def scenario():
            await asyncio.gather(*(upload() for _ in range(6)))

        asyncio.run(scenario())
        assert peak == 2


# ─── Upload verification ───────────────────────────────────────────────────────

def _sign_with_sha256(method: str, path: str, payload_sha256: str, params=()):
    """Sign an S3 request with a real payload digest (as boto3/aws-cli do over HTTP)."""
    now = datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = amz_date[:8]
    region, service = "us-east-1", "s3"
    scope = f"{date_stamp}/{region}/{service}/aws4_request"

    query = "&".join(
        f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in sorted(params)
    )
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_request = (
        f"{method}\n{path}\n{query}\n"
        f"host:testserver\nx-amz-content-sha256:{payload_sha256}\nx-amz-date:{amz_date}\n\n"
        f"{signed_headers}\n{payload_sha256}"
    )
    string_to_sign = (
        f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n"
        f"{hashlib.sha256(canonical_request.encode()).hexdigest()}"
    )

    key = f"AWS4{S3_SECRET_KEY}".encode()
    for part in (date_stamp, region, service, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()

    headers = {
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={S3_ACCESS_KEY}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_sha256,
    }
    return (f"{path}?{query}" if query else path), headers


def _put_signed(client, path, body, params=(), declared_body=None):
    """PUT with x-amz-content-sha256 = SHA-256 of declared_body (defaults to body)."""
    digest = hashlib.sha256(body if declared_body is None else declared_body).hexdigest()
    url, headers = _sign_with_sha256("PUT", path, digest, params)
    return client.put(url, content=body, headers=headers)


class TestUploadVerification:
    """Verify that uploads are checked against declared metadata (Issue #25)."""

    def test_put_shorter_than_content_length_returns_400(self, client, storage):
        """PUT where body is shorter than Content-Length → 400 IncompleteBody."""
        body = b"short"
        url, headers = _sign("PUT", "/storage/verify/short.bin")
        headers["Content-Length"] = str(len(body) + 100)  # declare more than actual

        resp = client.put(url, content=body, headers=headers)
        assert resp.status_code == 400
        assert "<Code>IncompleteBody</Code>" in resp.text
        assert not (storage / "verify" / "short.bin").exists()
        assert not list((storage / ".uploads").glob("tmp-*"))

    def test_put_wrong_md5_returns_400(self, client, storage):
        """PUT with wrong Content-MD5 → 400 BadDigest."""
        body = b"payload"
        url, headers = _sign("PUT", "/storage/verify/md5.bin")
        headers["Content-MD5"] = base64.b64encode(hashlib.md5(b"wrong").digest()).decode()

        resp = client.put(url, content=body, headers=headers)
        assert resp.status_code == 400
        assert "<Code>BadDigest</Code>" in resp.text
        assert not (storage / "verify" / "md5.bin").exists()

    def test_put_correct_md5_succeeds(self, client, storage):
        body = b"payload"
        url, headers = _sign("PUT", "/storage/verify/md5-ok.bin")
        headers["Content-MD5"] = base64.b64encode(hashlib.md5(body).digest()).decode()

        resp = client.put(url, content=body, headers=headers)
        assert resp.status_code == 200
        assert (storage / "verify" / "md5-ok.bin").read_bytes() == body

    @pytest.mark.parametrize("bad_md5", ["not-base64!", base64.b64encode(b"short").decode()])
    def test_put_malformed_md5_returns_invalid_digest(self, client, storage, bad_md5):
        """A Content-MD5 that is not a base64 16-byte digest → 400 InvalidDigest."""
        url, headers = _sign("PUT", "/storage/verify/bad-md5.bin")
        headers["Content-MD5"] = bad_md5

        resp = client.put(url, content=b"payload", headers=headers)
        assert resp.status_code == 400
        assert "<Code>InvalidDigest</Code>" in resp.text
        assert not (storage / "verify" / "bad-md5.bin").exists()

    def test_put_with_real_sha256_succeeds(self, client, storage):
        body = os.urandom(4096)
        resp = _put_signed(client, "/storage/verify/signed.bin", body)
        assert resp.status_code == 200
        assert (storage / "verify" / "signed.bin").read_bytes() == body

    def test_put_with_wrong_sha256_returns_400(self, client, storage):
        resp = _put_signed(client, "/storage/verify/badsha.bin", b"actual", declared_body=b"other")
        assert resp.status_code == 400
        assert "<Code>XAmzContentSHA256Mismatch</Code>" in resp.text
        assert not (storage / "verify" / "badsha.bin").exists()

    def test_unsigned_payload_with_correct_length_succeeds(self, client, storage):
        """UNSIGNED-PAYLOAD with correct Content-Length → 200."""
        body = b"unsigned payload"
        resp = _put(client, "/storage/verify/unsigned.bin", body)
        assert resp.status_code == 200
        assert (storage / "verify" / "unsigned.bin").read_bytes() == body

    def test_empty_object_with_zero_length_succeeds(self, client, storage):
        """Legitimately empty object (Content-Length: 0) → 200."""
        url, headers = _sign("PUT", "/storage/verify/empty.bin")
        headers["Content-Length"] = "0"

        resp = client.put(url, content=b"", headers=headers)
        assert resp.status_code == 200
        assert (storage / "verify" / "empty.bin").read_bytes() == b""

    def test_zero_byte_warning_only_when_replacing_data(self, client, storage, caplog):
        """The 0-byte warning fires when data is overwritten, not for new empty objects."""
        with caplog.at_level("WARNING", logger="pythowncloud.infrastructure.handlers.s3"):
            assert _put(client, "/storage/verify/new-empty.bin", b"").status_code == 200
        assert "0-byte object" not in caplog.text

        assert _put(client, "/storage/verify/emptied.bin", b"data").status_code == 200
        caplog.clear()
        with caplog.at_level("WARNING", logger="pythowncloud.infrastructure.handlers.s3"):
            assert _put(client, "/storage/verify/emptied.bin", b"").status_code == 200
        assert "replaced verify/emptied.bin (4 bytes) with 0-byte object" in caplog.text

    def test_upload_part_with_real_sha256_succeeds(self, client, storage):
        """Signed-payload UploadPart (boto3/aws-cli over HTTP) assembles correctly."""
        key = "verify/signed-mp.bin"
        upload_id = _initiate(client, key)
        bodies = [os.urandom(2048), os.urandom(1024)]
        etags = {}
        for n, body in enumerate(bodies, start=1):
            resp = _put_signed(
                client, f"/storage/{key}", body,
                [("partNumber", str(n)), ("uploadId", upload_id)],
            )
            assert resp.status_code == 200, resp.text
            etags[n] = resp.headers["ETag"]

        resp = _post(
            client, f"/storage/{key}", [("uploadId", upload_id)], _complete_xml(etags)
        )
        assert resp.status_code == 200
        assert (storage / key).read_bytes() == b"".join(bodies)

    def test_upload_part_with_wrong_sha256_returns_400(self, client, storage):
        key = "verify/badsha-mp.bin"
        upload_id = _initiate(client, key)
        resp = _put_signed(
            client, f"/storage/{key}", b"actual part",
            [("partNumber", "1"), ("uploadId", upload_id)],
            declared_body=b"something else",
        )
        assert resp.status_code == 400
        assert "<Code>XAmzContentSHA256Mismatch</Code>" in resp.text
        assert not (storage / ".uploads" / f"{upload_id}.part.1").exists()

    def test_complete_after_part_truncated_returns_400(self, client, storage):
        """CompleteMultipartUpload after part file was truncated → 400 InvalidPart."""
        key = "verify/truncated.bin"
        upload_id = _initiate(client, key)
        bodies = [os.urandom(2048), os.urandom(2048)]
        etags = {}
        for n, body in enumerate(bodies, start=1):
            resp = _put(
                client, f"/storage/{key}", body,
                [("partNumber", str(n)), ("uploadId", upload_id)],
            )
            assert resp.status_code == 200
            etags[n] = resp.headers["ETag"]

        # Truncate part 2 to simulate corruption
        part_file = storage / ".uploads" / f"{upload_id}.part.2"
        assert part_file.exists()
        part_file.write_bytes(b"truncated")

        resp = _post(
            client, f"/storage/{key}", [("uploadId", upload_id)], _complete_xml(etags)
        )

        assert resp.status_code == 400
        assert "<Code>InvalidPart</Code>" in resp.text
        assert not (storage / key).exists()


class TestVerifyPayload:
    """Unit tests for _verify_payload edge cases that TestClient cannot send."""

    @staticmethod
    def _request(headers: dict) -> Request:
        raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        return Request({"type": "http", "method": "PUT", "headers": raw, "query_string": b""})

    @pytest.mark.parametrize("value", ["10, 10", "abc", "-1"])
    def test_malformed_content_length_is_invalid_argument(self, value):
        error = s3._verify_payload(self._request({"Content-Length": value}), 10, None, "", "k")
        assert error is not None and error[0] == "InvalidArgument"

    def test_real_sha256_without_computed_digest_is_refused(self):
        req = self._request({"x-amz-content-sha256": "a" * 64})
        error = s3._verify_payload(req, 0, None, "", "k")
        assert error is not None and error[0] == "InternalError"


# ─── aws-chunked bodies (issue #46) ────────────────────────────────────────────

from pythowncloud.s3_chunked import AwsChunkedDecoder, ChunkedBodyError  # noqa: E402

UNSIGNED_TRAILER = "STREAMING-UNSIGNED-PAYLOAD-TRAILER"
SIGNED = "STREAMING-AWS4-HMAC-SHA256-PAYLOAD"


def _crc32_b64(data: bytes) -> str:
    import zlib
    return base64.b64encode(zlib.crc32(data).to_bytes(4, "big")).decode()


def _sha256_b64(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


def _frame(data: bytes, chunk_size: int = 64 * 1024, trailers=(), signed: bool = False) -> bytes:
    """Frame data as an aws-chunked body, the way the AWS SDKs send it."""
    sig = ";chunk-signature=" + "0" * 64 if signed else ""
    out = bytearray()
    for start in range(0, len(data), chunk_size):
        chunk = data[start:start + chunk_size]
        out += f"{len(chunk):x}{sig}\r\n".encode() + chunk + b"\r\n"
    out += f"0{sig}\r\n".encode()
    for name, value in trailers:
        out += f"{name}:{value}\r\n".encode()
    return bytes(out + b"\r\n")


def _put_chunked(client, path, data, *, payload_hash=UNSIGNED_TRAILER, trailers=(),
                 params=(), decoded_length=None, body=None, extra_headers=None, chunk_size=64 * 1024):
    url, headers = _sign("PUT", path, params, payload_hash=payload_hash)
    headers["Content-Encoding"] = "aws-chunked"
    headers["x-amz-decoded-content-length"] = str(len(data) if decoded_length is None else decoded_length)
    if trailers:
        headers["x-amz-trailer"] = ",".join(name for name, _ in trailers)
    headers.update(extra_headers or {})
    if body is None:
        body = _frame(data, chunk_size, trailers, signed=payload_hash.startswith("STREAMING-AWS4-HMAC"))
    return client.put(url, content=body, headers=headers)


def _decode(pieces, announced=frozenset()):
    async def stream():
        for piece in pieces:
            yield piece

    async def run():
        decoder = AwsChunkedDecoder(stream(), announced=frozenset(announced))
        data = b"".join([chunk async for chunk in decoder.chunks()])
        return data, decoder

    return asyncio.run(run())


class TestAwsChunkedDecoder:
    def test_decodes_whole_and_byte_by_byte(self):
        data = os.urandom(200_000)
        framed = _frame(data, 65536, [("x-amz-checksum-crc32", _crc32_b64(data))])
        for pieces in ([framed], [framed[i:i + 1] for i in range(len(framed))]):
            decoded, decoder = _decode(pieces, {"x-amz-checksum-crc32"})
            assert decoded == data
            assert decoder.raw_size == len(framed)
            assert decoder.decoded_size == len(data)
            assert decoder.trailers == {"x-amz-checksum-crc32": _crc32_b64(data)}
            assert decoder.checksum_error(None) is None

    def test_strips_chunk_signatures(self):
        data = b"hello world" * 1000
        decoded, decoder = _decode([_frame(data, 4096, signed=True)])
        assert decoded == data and decoder.trailers == {}

    def test_accepts_body_without_final_blank_line(self):
        decoded, decoder = _decode([b"2\r\nb\n\r\n0\r\nx-amz-checksum-crc64nvme:AAAAAAAAAAA=\r\n"])
        assert decoded == b"b\n"
        assert "x-amz-checksum-crc64nvme" in decoder.trailers

    def test_empty_body(self):
        decoded, decoder = _decode([b"0\r\n\r\n"])
        assert decoded == b"" and decoder.decoded_size == 0

    @pytest.mark.parametrize("framed", [
        b"",
        b"5\r\nabc",
        b"5\r\nabcde\r\n",
        b"5\r\nabcde\r\n0\r\nx-amz-checksum-crc32:AAAA",
    ])
    def test_truncated_body_is_incomplete(self, framed):
        with pytest.raises(ChunkedBodyError) as e:
            _decode([framed])
        assert e.value.code == "IncompleteBody"

    @pytest.mark.parametrize("framed", [
        b"zz\r\nab\r\n0\r\n\r\n",                       # not hex
        b"2\r\nabXX0\r\n\r\n",                           # no CRLF after the data
        b"0\r\nno-colon\r\n\r\n",                        # malformed trailer
        b"0\r\n\r\nextra",                               # bytes after the end
        b"1" * (16 * 1024),                              # size line too long
        b"0\r\n" + b"x-a:" + b"b" * (20 * 1024) + b"\r\n\r\n",  # trailer line too long
    ])
    def test_malformed_body_is_invalid_request(self, framed):
        with pytest.raises(ChunkedBodyError) as e:
            _decode([framed])
        assert e.value.code == "InvalidRequest"

    def test_announced_trailer_missing(self):
        _, decoder = _decode([_frame(b"abc")], {"x-amz-checksum-crc32"})
        assert decoder.checksum_error(None)[0] == "InvalidRequest"

    def test_unannounced_checksum_trailer(self):
        _, decoder = _decode([_frame(b"abc", trailers=[("x-amz-checksum-crc32", _crc32_b64(b"abc"))])])
        assert decoder.checksum_error(None)[0] == "InvalidRequest"

    def test_sha1_trailer(self):
        data = b"some data"
        good = base64.b64encode(hashlib.sha1(data).digest()).decode()
        _, decoder = _decode([_frame(data, trailers=[("x-amz-checksum-sha1", good)])], {"x-amz-checksum-sha1"})
        assert decoder.checksum_error(None) is None
        _, decoder = _decode([_frame(data + b"!", trailers=[("x-amz-checksum-sha1", good)])], {"x-amz-checksum-sha1"})
        assert decoder.checksum_error(None)[0] == "BadDigest"


class TestAwsChunkedUploads:
    def test_put_with_crc32_trailer_stores_payload(self, client, storage):
        data = os.urandom(300_000)
        resp = _put_chunked(client, "/storage/chunked/crc32.bin", data,
                            trailers=[("x-amz-checksum-crc32", _crc32_b64(data))])
        assert resp.status_code == 200, resp.text
        assert resp.headers["ETag"] == f'"{hashlib.md5(data).hexdigest()}"'
        assert (storage / "chunked" / "crc32.bin").read_bytes() == data

    def test_put_small_file_like_aws_cli(self, client, storage):
        """The issue's case: 2 bytes with a crc64nvme trailer (accepted unchecked)."""
        resp = _put_chunked(client, "/storage/chunked/b.txt", b"b\n",
                            trailers=[("x-amz-checksum-crc64nvme", "1oqnuAfhqvo=")])
        assert resp.status_code == 200, resp.text
        assert (storage / "chunked" / "b.txt").read_bytes() == b"b\n"

    def test_put_with_sha256_trailer(self, client, storage):
        data = os.urandom(5000)
        resp = _put_chunked(client, "/storage/chunked/sha.bin", data,
                            trailers=[("x-amz-checksum-sha256", _sha256_b64(data))])
        assert resp.status_code == 200, resp.text
        assert (storage / "chunked" / "sha.bin").read_bytes() == data

    def test_signed_chunks_are_stripped(self, client, storage):
        data = os.urandom(150_000)
        resp = _put_chunked(client, "/storage/chunked/signed.bin", data, payload_hash=SIGNED)
        assert resp.status_code == 200, resp.text
        assert (storage / "chunked" / "signed.bin").read_bytes() == data

    def test_wrong_decoded_length_is_incomplete_body(self, client, storage):
        resp = _put_chunked(client, "/storage/chunked/short.bin", b"abc", decoded_length=4)
        assert resp.status_code == 400
        assert "<Code>IncompleteBody</Code>" in resp.text
        assert not (storage / "chunked" / "short.bin").exists()

    @pytest.mark.parametrize("name, value", [
        ("x-amz-checksum-crc32", _crc32_b64(b"other")),
        ("x-amz-checksum-sha256", _sha256_b64(b"other")),
    ])
    def test_bad_trailer_checksum_is_bad_digest(self, client, storage, name, value):
        resp = _put_chunked(client, "/storage/chunked/bad.bin", b"payload", trailers=[(name, value)])
        assert resp.status_code == 400
        assert "<Code>BadDigest</Code>" in resp.text
        assert not (storage / "chunked" / "bad.bin").exists()

    def test_truncated_framing_is_incomplete_body(self, client, storage):
        resp = _put_chunked(client, "/storage/chunked/trunc.bin", b"abcde", body=b"5\r\nabcde\r\n")
        assert resp.status_code == 400
        assert "<Code>IncompleteBody</Code>" in resp.text
        assert not (storage / "chunked" / "trunc.bin").exists()

    def test_content_md5_covers_decoded_bytes(self, client, storage):
        data = b"md5 me"
        good = base64.b64encode(hashlib.md5(data).digest()).decode()
        resp = _put_chunked(client, "/storage/chunked/md5.bin", data, extra_headers={"Content-MD5": good})
        assert resp.status_code == 200, resp.text
        bad = base64.b64encode(hashlib.md5(b"x").digest()).decode()
        resp = _put_chunked(client, "/storage/chunked/md5-bad.bin", data, extra_headers={"Content-MD5": bad})
        assert resp.status_code == 400 and "<Code>BadDigest</Code>" in resp.text

    def test_unsupported_streaming_variant_is_501(self, client, storage):
        resp = _put_chunked(client, "/storage/chunked/ecdsa.bin", b"abc",
                            payload_hash="STREAMING-AWS4-ECDSA-P256-SHA256-PAYLOAD")
        assert resp.status_code == 501
        assert "<Code>NotImplemented</Code>" in resp.text
        assert not (storage / "chunked" / "ecdsa.bin").exists()

    def test_multipart_with_chunked_parts(self, client, storage):
        key = "chunked/mp.bin"
        bodies = [os.urandom(700_000), os.urandom(12_345)]
        upload_id = _initiate(client, key)
        etags = {}
        for n, data in enumerate(bodies, start=1):
            resp = _put_chunked(
                client, f"/storage/{key}", data,
                trailers=[("x-amz-checksum-sha256", _sha256_b64(data))],
                params=[("partNumber", str(n)), ("uploadId", upload_id)],
            )
            assert resp.status_code == 200, resp.text
            assert resp.headers["ETag"] == f'"{hashlib.md5(data).hexdigest()}"'
            etags[n] = resp.headers["ETag"]

        resp = _post(client, f"/storage/{key}", [("uploadId", upload_id)], _complete_xml(etags))
        assert resp.status_code == 200, resp.text
        assert (storage / key).read_bytes() == b"".join(bodies)

    def test_part_with_bad_trailer_is_not_kept(self, client, storage):
        key = "chunked/mp-bad.bin"
        upload_id = _initiate(client, key)
        resp = _put_chunked(
            client, f"/storage/{key}", b"part data",
            trailers=[("x-amz-checksum-crc32", _crc32_b64(b"other"))],
            params=[("partNumber", "1"), ("uploadId", upload_id)],
        )
        assert resp.status_code == 400 and "<Code>BadDigest</Code>" in resp.text
        assert not (storage / ".uploads" / f"{upload_id}.part.1").exists()
