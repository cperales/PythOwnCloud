"""
UploadService and MultipartService against the in-memory adapters: no HTTP,
no disk, no database.
"""

import asyncio
import hashlib
import logging

import pytest

from pythowncloud.application.services import MultipartService, UploadService
from pythowncloud.domain.entities import StoredFile
from pythowncloud.domain.events import FileStored
from pythowncloud.domain.exceptions import (
    InvalidPath,
    InvalidUploadPart,
    IsAFolder,
    NoSuchUpload,
    NotAFolder,
    RootNotAllowed,
    TooLarge,
)
from pythowncloud.infrastructure.repositories.memory import (
    InMemoryBlobStore,
    InMemoryFileIndex,
    InMemoryMultipartStore,
    InMemoryStaging,
)


class RecordingBus:
    def __init__(self):
        self.events = []

    async def publish(self, event):
        self.events.append(event)


def run(coro):
    return asyncio.run(coro)


async def chunks(*parts):
    for part in parts:
        yield part


def md5(data):
    return hashlib.md5(data).hexdigest()


@pytest.fixture
def uploads():
    index, blobs = InMemoryFileIndex(), InMemoryBlobStore()
    blobs.add_folder("docs")
    blobs.add_file("top.txt", content=b"old")
    return UploadService(index, blobs, InMemoryStaging(), RecordingBus())


async def _upload(uploads, path, *body, **receive):
    async with uploads.staged() as staged:
        await uploads.receive(staged, chunks(*body), **receive)
        return await uploads.store(staged, path)


class TestCheckTarget:
    def test_new_path_and_replaced_file(self, uploads):
        assert run(uploads.check_target("/docs/new.txt")).replaces is None
        assert run(uploads.check_target("top.txt")).replaces == 3

    @pytest.mark.parametrize("path", ["", "/", ".", "docs/.."])
    def test_root(self, uploads, path):
        with pytest.raises(RootNotAllowed):
            run(uploads.check_target(path))

    def test_traversal(self, uploads):
        with pytest.raises(InvalidPath):
            run(uploads.check_target("../x"))

    def test_folder(self, uploads):
        with pytest.raises(IsAFolder):
            run(uploads.check_target("docs"))

    @pytest.mark.parametrize("path", ["top.txt/a", "top.txt/a/b/c"])
    def test_file_as_parent(self, uploads, path):
        with pytest.raises(NotAFolder):
            run(uploads.check_target(path))


class TestStore:
    def test_stores_indexes_and_publishes(self, uploads):
        entry = run(_upload(uploads, "docs/a.TXT", b"ab", b"c"))

        assert entry.path == "docs/a.TXT" and entry.size == 3 and entry.extension == "txt"
        assert entry.checksum == hashlib.sha256(b"abc").hexdigest() and entry.md5 == md5(b"abc")
        assert uploads.blobs.contents["docs/a.TXT"] == b"abc"
        assert uploads.index.entries["docs/a.TXT"] == entry
        assert uploads.events.events == [FileStored("docs/a.TXT")]
        assert uploads.staging.open_files == 0

    def test_limit_stores_nothing(self, uploads):
        with pytest.raises(TooLarge):
            run(_upload(uploads, "big.bin", b"ab", b"cd", max_bytes=3))
        assert "big.bin" not in uploads.blobs.files and uploads.events.events == []
        assert uploads.staging.open_files == 0

    def test_exactly_the_limit_is_fine(self, uploads):
        assert run(_upload(uploads, "fits.bin", b"abc", max_bytes=3)).size == 3

    def test_broken_body_keeps_the_old_file(self, uploads):
        async def broken():
            yield b"partial"
            raise OSError("gone")

        async def go():
            async with uploads.staged() as staged:
                await uploads.receive(staged, broken())
                await uploads.store(staged, "top.txt")

        with pytest.raises(OSError):
            run(go())
        assert uploads.blobs.contents["top.txt"] == b"old"
        assert uploads.staging.open_files == 0

    def test_index_failure_is_logged_and_the_upload_stands(self, uploads, monkeypatch, caplog):
        async def fail(entry):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(uploads.index, "upsert", fail)
        with caplog.at_level(logging.WARNING):
            run(_upload(uploads, "a.txt", b"a"))

        assert uploads.blobs.contents["a.txt"] == b"a"
        assert uploads.events.events == [FileStored("a.txt")]
        assert "next scan repairs it" in caplog.text


class RecordingStaging(InMemoryStaging):
    """Records the size of every write the service makes."""

    def __init__(self):
        super().__init__()
        self.writes = []

    def open(self, *, sha256=True):
        staging = self
        inner = super().open(sha256=sha256)

        class Recorded:
            async def __aenter__(self):
                staged = await inner.__aenter__()
                write = staged.write

                async def recorded(chunk):
                    staging.writes.append(len(chunk))
                    await write(chunk)

                staged.write = recorded
                return staged

            async def __aexit__(self, *exc):
                return await inner.__aexit__(*exc)

        return Recorded()


def _buffered(buffer_bytes):
    staging = RecordingStaging()
    service = UploadService(
        InMemoryFileIndex(), InMemoryBlobStore(), staging, RecordingBus(), buffer_bytes=buffer_bytes
    )
    return service, staging


class TestBuffering:
    """Chunks reach the staged file in writes of at least buffer_bytes (issue #15)."""

    def test_small_chunks_are_batched(self):
        uploads, staging = _buffered(10)
        body = [bytes([i]) * 3 for i in range(9)]  # 27 bytes in 3-byte chunks

        entry = run(_upload(uploads, "a.bin", *body))

        whole = b"".join(body)
        assert staging.writes == [12, 12, 3]
        assert uploads.blobs.contents["a.bin"] == whole and entry.size == len(whole)
        assert entry.checksum == hashlib.sha256(whole).hexdigest() and entry.md5 == md5(whole)

    def test_a_large_chunk_is_one_write(self):
        uploads, staging = _buffered(10)
        run(_upload(uploads, "a.bin", b"x" * 25, b"y"))
        assert staging.writes == [25, 1]

    def test_empty_body_makes_no_write(self):
        uploads, staging = _buffered(10)
        entry = run(_upload(uploads, "empty.bin", b"", b""))
        assert staging.writes == [] and entry.size == 0
        assert uploads.blobs.contents["empty.bin"] == b""

    def test_limit_counts_buffered_bytes(self):
        uploads, staging = _buffered(100)
        with pytest.raises(TooLarge):
            run(_upload(uploads, "big.bin", b"ab", b"cd", max_bytes=3))
        assert staging.writes == [] and "big.bin" not in uploads.blobs.files

    def test_exactly_the_limit_with_buffering(self):
        uploads, staging = _buffered(100)
        assert run(_upload(uploads, "fits.bin", b"ab", b"c", max_bytes=3)).size == 3
        assert staging.writes == [3]

    def test_server_container_uses_the_setting(self, monkeypatch):
        from pythowncloud.config import settings
        from pythowncloud.infrastructure.container import (
            build_default_container,
            build_memory_container,
        )

        monkeypatch.setattr(settings, "upload_buffer_bytes", 4096)
        assert build_default_container().uploads.buffer_bytes == 4096
        assert build_memory_container().uploads.buffer_bytes == 1024 * 1024


@pytest.fixture
def multipart(uploads):
    return MultipartService(InMemoryMultipartStore(), uploads)


async def _parts(multipart, upload_id, *bodies):
    """Upload bodies as parts 1..n; returns the claimed {number: etag}."""
    for number, body in enumerate(bodies, 1):
        async with multipart.uploads.staged() as staged:
            await staged.write(body)
            await multipart.save_part(upload_id, number, staged)
    return {number: f'"{md5(body)}"' for number, body in enumerate(bodies, 1)}


class TestMultipart:
    def test_complete_joins_parts_in_number_order(self, multipart):
        async def go():
            upload_id = await multipart.initiate("m.bin")
            claimed = await _parts(multipart, upload_id, b"first-", b"second")
            entry = await multipart.complete(upload_id, "m.bin", dict(reversed(claimed.items())))
            return upload_id, entry

        upload_id, entry = run(go())

        assert multipart.uploads.blobs.contents["m.bin"] == b"first-second"
        assert isinstance(entry, StoredFile) and entry.md5 == f"{md5(b'first-second')}-2"
        assert entry.checksum == hashlib.sha256(b"first-second").hexdigest()
        assert multipart.uploads.events.events == [FileStored("m.bin")]
        with pytest.raises(NoSuchUpload):
            run(multipart.parts(upload_id))

    @pytest.mark.parametrize("claimed, reason", [
        ({}, "empty"),
        ({3: "x"}, "missing"),
        ({1: '"0"'}, "etag"),
    ])
    def test_bad_part_list_keeps_the_upload_and_the_old_file(self, multipart, claimed, reason):
        async def go():
            upload_id = await multipart.initiate("top.txt")
            await _parts(multipart, upload_id, b"new")
            with pytest.raises(InvalidUploadPart) as refused:
                await multipart.complete(upload_id, "top.txt", claimed)
            return refused.value, await multipart.parts(upload_id)

        error, parts = run(go())

        assert error.reason == reason and list(parts) == [1]
        assert multipart.uploads.blobs.contents["top.txt"] == b"old"

    def test_bad_target_is_refused_before_joining(self, multipart, monkeypatch):
        def assemble(upload_id, numbers):
            raise AssertionError("parts were joined")

        async def go():
            upload_id = await multipart.initiate("docs")
            claimed = await _parts(multipart, upload_id, b"x")
            monkeypatch.setattr(multipart.store, "assemble", assemble)
            await multipart.complete(upload_id, "docs", claimed)

        with pytest.raises(IsAFolder):
            run(go())

    def test_unknown_upload(self, multipart):
        with pytest.raises(NoSuchUpload):
            run(multipart.complete("s3-nope", "a", {1: "x"}))
        run(multipart.abort("s3-nope"))  # no error
