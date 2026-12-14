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


def _sign(method: str, path: str, params=()):
    """Sign an S3 request (SigV4, UNSIGNED-PAYLOAD). Returns (url, headers)."""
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
        f"host;x-amz-date\nUNSIGNED-PAYLOAD"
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
        "x-amz-content-sha256": "UNSIGNED-PAYLOAD",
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
