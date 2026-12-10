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
import pythowncloud.uploads as uploads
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

    # Other test files may have left burst deferral active; thumbnails must
    # not be deferred in these tests.
    thumbnails._burst_active = False
    thumbnails._upload_timestamps.clear()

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

        thumb = cache / "thumbnails" / "relocated-photo.png.webp"
        assert thumb.exists(), "thumbnail should land in the relocated dir"
        assert not (storage / ".thumbnails").exists()

        # served over HTTP from the new location
        r2 = client.get("/thumb/relocated-photo.png", headers={"X-API-Key": API_KEY})
        assert r2.status_code == 200
        assert r2.content == thumb.read_bytes()