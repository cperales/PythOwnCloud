"""
Tests for relocating the write-heaviest folders out of storage_path:
- POC_TUS_UPLOAD_DIR: staging dir for completed uploads (default: .uploads/)
- POC_THUMBNAILS_DIR: generated thumbnails (default: .thumbnails/)

Covers:
- Settings: relocated dirs are used when set, old hidden dirs when empty
- finalize_upload(): atomic os.replace fast path, and the staged-copy fallback
  when os.replace() fails with EXDEV (staging dir on a different filesystem)
- End-to-end: an upload completes when staging is cross-device, and thumbnails
  are written to and served from the relocated dir
"""

import errno
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import pythowncloud.config as config
import pythowncloud.thumbnails as thumbnails
import pythowncloud.infrastructure.repositories.local_staging as uploads
from pythowncloud.config import Settings

API_KEY = "test-secret-key-cache-dirs"

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None, reason="ffmpeg not available"
)


# ─── Config unit tests ───────────────────────────────────────────────────────


class TestRelocatedDirSettings:
    def test_relocated_dirs_are_used_when_set(self):
        s = Settings(
            storage_path="/data",
            thumbnails_dir="/cache/thumbs",
            tus_upload_dir="/cache/uploads",
        )
        assert s.thumbnails_path == Path("/cache/thumbs")
        assert s.tus_upload_path == Path("/cache/uploads")

    def test_empty_dirs_fall_back_to_storage(self):
        s = Settings(storage_path="/data")
        assert s.thumbnails_path == Path("/data/.thumbnails")
        assert s.tus_upload_path == Path("/data/.uploads")

    def test_env_vars_are_honored(self, monkeypatch):
        monkeypatch.setenv("POC_THUMBNAILS_DIR", "/env/thumbs")
        monkeypatch.setenv("POC_TUS_UPLOAD_DIR", "/env/uploads")
        s = Settings(storage_path="/data")
        assert s.thumbnails_path == Path("/env/thumbs")
        assert s.tus_upload_path == Path("/env/uploads")


# ─── finalize_upload unit tests ──────────────────────────────────────────────


class TestFinalizeUpload:
    def test_same_filesystem_uses_a_single_replace(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        src.write_bytes(b"payload")
        dst = tmp_path / "dst" / "final"
        dst.parent.mkdir()

        real_replace = os.replace
        calls = []

        def counting_replace(s, d):
            calls.append((s, d))
            real_replace(s, d)

        monkeypatch.setattr(os, "replace", counting_replace)
        uploads.finalize_upload(src, dst)

        assert dst.read_bytes() == b"payload"
        assert not src.exists()
        assert len(calls) == 1  # fast path: no staged copy

    def test_exdev_falls_back_to_staged_copy(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        payload = b"cross-device payload" * 100
        src.write_bytes(payload)
        dst_dir = tmp_path / "dst"
        dst_dir.mkdir()
        dst = dst_dir / "final"

        real_replace = os.replace
        first = True

        def replace_exdev_once(s, d):
            nonlocal first
            if first:
                first = False
                raise OSError(errno.EXDEV, "cross-device link")
            real_replace(s, d)

        monkeypatch.setattr(os, "replace", replace_exdev_once)
        uploads.finalize_upload(src, dst)

        assert dst.read_bytes() == payload
        assert not src.exists()
        # no half-copied leftovers next to the final file
        assert list(dst_dir.iterdir()) == [dst]

    def test_exdev_failure_leaves_no_staged_leftovers(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        src.write_bytes(b"payload")
        dst_dir = tmp_path / "dst"
        dst_dir.mkdir()
        dst = dst_dir / "final"

        def always_fail(s, d):
            raise OSError(errno.EXDEV, "cross-device link")

        monkeypatch.setattr(os, "replace", always_fail)
        with pytest.raises(OSError):
            uploads.finalize_upload(src, dst)

        assert not dst.exists()
        assert list(dst_dir.iterdir()) == []


# ─── End-to-end tests with a relocated layout ────────────────────────────────


@pytest.fixture()
def relocated(tmp_path, monkeypatch):
    """Storage on one tree, staging + thumbnails on another (cross-device layout)."""
    storage = tmp_path / "storage"
    cache = tmp_path / "cache"
    storage.mkdir()
    cache.mkdir()

    monkeypatch.setattr(config.settings, "storage_path", str(storage))
    monkeypatch.setattr(config.settings, "db_path_dir", str(tmp_path / "db"))
    monkeypatch.setattr(config.settings, "thumbnails_dir", str(cache / "thumbnails"))
    monkeypatch.setattr(config.settings, "tus_upload_dir", str(cache / "uploads"))
    monkeypatch.setattr(config.settings, "api_key", API_KEY)

    # Background thumbnails start as soon as the upload is stored
    monkeypatch.setattr(config.settings, "thumb_idle_seconds", 0)

    return storage, cache


@pytest.fixture()
def client(relocated):
    import pythowncloud.main as main

    with TestClient(main.app) as c:
        yield c


@pytest.fixture()
def sample_png(tmp_path):
    path = tmp_path / "src.png"
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=red:s=64x64",
            "-frames:v", "1", str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


class TestRelocatedUploads:
    def test_upload_lands_in_storage_and_staging_is_clean(self, client, relocated):
        storage, cache = relocated
        payload = b"hello relocated world" * 100
        r = client.put(
            "/files/plain.bin", content=payload, headers={"X-API-Key": API_KEY}
        )
        assert r.status_code == 200
        assert (storage / "plain.bin").read_bytes() == payload
        # staging dir was created (with parents) and holds no leftovers
        assert (cache / "uploads").is_dir()
        assert list((cache / "uploads").iterdir()) == []

    def test_upload_completes_when_staging_is_cross_device(
        self, client, relocated, monkeypatch
    ):
        """Staging dir on a different filesystem: os.replace() raises EXDEV."""
        storage, cache = relocated
        payload = b"cross-device payload" * 1000

        real_replace = os.replace
        first = True

        def replace_exdev_once(s, d):
            nonlocal first
            if first:
                first = False
                raise OSError(errno.EXDEV, "simulated cross-device rename")
            real_replace(s, d)

        monkeypatch.setattr(os, "replace", replace_exdev_once)

        r = client.put(
            "/files/cross-device.bin", content=payload, headers={"X-API-Key": API_KEY}
        )
        assert r.status_code == 200
        assert (storage / "cross-device.bin").read_bytes() == payload
        assert list((cache / "uploads").iterdir()) == []

    def test_staging_dir_is_created_with_parents(self, tmp_path, monkeypatch):
        nested = tmp_path / "deep" / "nested" / "uploads"
        monkeypatch.setattr(config.settings, "tus_upload_dir", str(nested))
        p = uploads.new_temp_path()
        assert nested.is_dir()
        assert p.parent == nested


class TestRelocatedThumbnails:
    @needs_ffmpeg
    def test_thumbnail_written_to_and_served_from_relocated_dir(
        self, client, relocated, sample_png
    ):
        storage, cache = relocated
        r = client.put(
            "/files/relocated-photo.png",
            content=sample_png.read_bytes(),
            headers={"X-API-Key": API_KEY},
        )
        assert r.status_code == 200
        client.portal.call(client.app.state.container.thumbnail_queue.wait_empty)

        thumb = cache / "thumbnails" / "relocated-photo.png.webp"
        assert thumb.exists(), "thumbnail should land in the relocated dir"
        assert not (storage / ".thumbnails").exists()

        # served over HTTP from the new location
        r2 = client.get("/thumb/relocated-photo.png", headers={"X-API-Key": API_KEY})
        assert r2.status_code == 200
        assert r2.content == thumb.read_bytes()

# ─── The cross-device copy must not block the event loop ─────────────────────


def _exdev_once(monkeypatch):
    """Make the first os.replace() raise EXDEV, as with staging on another disk."""
    real_replace = os.replace
    first = True

    def replace(s, d):
        nonlocal first
        if first:
            first = False
            raise OSError(errno.EXDEV, "simulated cross-device rename")
        real_replace(s, d)

    monkeypatch.setattr(os, "replace", replace)


class TestFinalizeDoesNotBlock:
    def test_server_answers_while_an_upload_is_copied_across_devices(
        self, relocated, monkeypatch
    ):
        """A slow cross-device copy must run off the event loop.

        The copy is held open until /health has answered. If finalize_upload()
        ran on the event loop, /health could only answer after the copy was
        released by the timeout, and the copy would already be finished.
        """
        import asyncio
        import threading

        import httpx

        import pythowncloud.main as main

        storage, _ = relocated
        _exdev_once(monkeypatch)

        copy_started = threading.Event()
        release_copy = threading.Event()
        copy_finished = threading.Event()
        real_copy = shutil.copyfileobj

        def slow_copy(src, dst, length=0):
            copy_started.set()
            release_copy.wait(timeout=5)
            real_copy(src, dst, length)
            copy_finished.set()

        monkeypatch.setattr(uploads.shutil, "copyfileobj", slow_copy)

        async def scenario():
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                upload = asyncio.create_task(
                    c.put(
                        "/files/big.bin",
                        content=b"x" * 4096,
                        headers={"X-API-Key": API_KEY},
                    )
                )
                await asyncio.to_thread(copy_started.wait, 5)
                health = await asyncio.wait_for(c.get("/health"), timeout=10)
                answered_during_copy = not copy_finished.is_set()
                release_copy.set()
                return health, answered_during_copy, await upload

        health, answered_during_copy, upload = asyncio.run(scenario())

        assert health.status_code == 200
        assert answered_during_copy, "/health was blocked until the copy finished"
        assert upload.status_code == 200
        assert (storage / "big.bin").read_bytes() == b"x" * 4096


# ─── Staged copies are hidden and cleaned up after a crash ───────────────────


class TestStagedCopies:
    def test_staged_copy_is_hidden_while_in_flight(self, relocated, monkeypatch):
        storage, cache = relocated
        (cache / "uploads").mkdir(parents=True)
        src = cache / "uploads" / "tmp-1"
        src.write_bytes(b"payload")
        target = storage / "photo.jpg"
        _exdev_once(monkeypatch)

        seen = {}
        real_copy = shutil.copyfileobj

        def spy_copy(fsrc, fdst, length=0):
            seen["staged"] = Path(fdst.name).name
            seen["markers"] = [p.name for p in (cache / "uploads").glob("staged-*")]
            real_copy(fsrc, fdst, length)

        monkeypatch.setattr(uploads.shutil, "copyfileobj", spy_copy)
        uploads.finalize_upload(src, target)

        assert seen["staged"].startswith(uploads.STAGED_PREFIX)
        assert len(seen["markers"]) == 1, "the in-flight copy should be recorded"
        assert target.read_bytes() == b"payload"
        # marker and staged copy are gone once the move is done
        assert list((cache / "uploads").glob("staged-*")) == []
        assert [p.name for p in storage.iterdir()] == ["photo.jpg"]

    def _orphan(self, cache, staged, age_hours):
        """Leave a marker as a crash mid-copy would, aged by age_hours."""
        (cache / "uploads").mkdir(parents=True, exist_ok=True)
        marker = cache / "uploads" / "staged-abc"
        marker.write_text(str(staged))
        old = marker.stat().st_mtime - age_hours * 3600
        os.utime(marker, (old, old))
        return marker

    def test_cleanup_removes_an_orphaned_staged_copy(self, relocated):
        storage, cache = relocated
        staged = storage / "sub" / (uploads.STAGED_PREFIX + "abc")
        staged.parent.mkdir()
        staged.write_bytes(b"half a file")
        marker = self._orphan(cache, staged, age_hours=48)

        uploads._cleanup_sync()

        assert not staged.exists()
        assert not marker.exists()

    def test_cleanup_keeps_a_recent_staged_copy(self, relocated):
        storage, cache = relocated
        staged = storage / (uploads.STAGED_PREFIX + "abc")
        staged.write_bytes(b"copy in progress")
        marker = self._orphan(cache, staged, age_hours=0)

        uploads._cleanup_sync()

        assert staged.exists()
        assert marker.exists()

    def test_cleanup_never_deletes_outside_storage_or_other_names(
        self, relocated, tmp_path
    ):
        storage, cache = relocated
        outside = tmp_path / (uploads.STAGED_PREFIX + "abc")
        outside.write_bytes(b"not ours")
        user_file = storage / "notes.txt"
        user_file.write_bytes(b"user data")

        self._orphan(cache, outside, age_hours=48)
        uploads._cleanup_sync()
        self._orphan(cache, user_file, age_hours=48)
        uploads._cleanup_sync()

        assert outside.exists()
        assert user_file.exists()
        assert list((cache / "uploads").glob("staged-*")) == []


# ─── Directory deletes run off the loop and take their thumbnails along ──────


class TestDirectoryDelete:
    def test_delete_dir_removes_its_thumbnails(self, relocated):
        import pythowncloud.main as main

        storage, cache = relocated
        (storage / "album" / "2026").mkdir(parents=True)
        (storage / "album" / "2026" / "a.jpg").write_bytes(b"jpg")
        (storage / "keep.jpg").write_bytes(b"jpg")
        thumbs = cache / "thumbnails"
        (thumbs / "album" / "2026").mkdir(parents=True)
        (thumbs / "album" / "2026" / "a.jpg.webp").write_bytes(b"webp")
        (thumbs / "keep.jpg.webp").write_bytes(b"webp")

        # Start the app only now: on a fresh DB it scans storage in the
        # background and deletes thumbnails whose source it did not see, so
        # every file must exist before that scan starts.
        with TestClient(main.app) as client:
            r = client.delete("/dirs/album", headers={"X-API-Key": API_KEY})

        assert r.status_code == 200
        assert not (storage / "album").exists()
        assert not (thumbs / "album").exists()
        assert (thumbs / "keep.jpg.webp").exists()

    def test_thumbnail_tree_removal_never_leaves_the_thumbnails_root(self, relocated):
        _, cache = relocated
        thumbs = cache / "thumbnails"
        thumbs.mkdir(parents=True, exist_ok=True)
        (thumbs / "keep.jpg.webp").write_bytes(b"webp")
        (cache / "sibling").mkdir()

        for rel in ("", ".", "..", "../sibling"):
            thumbnails.remove_thumbnail_tree(rel)

        assert (thumbs / "keep.jpg.webp").exists()
        assert (cache / "sibling").exists()
