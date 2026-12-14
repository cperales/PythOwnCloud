"""
ffmpeg thumbnail generation (issue #23):
- an ffmpeg that runs past thumb_ffmpeg_timeout_seconds is killed and reaped,
  and its semaphore slot is free again; a timed-out video is not retried
- a cancelled caller kills its ffmpeg too, and one that exits right at the
  deadline is not an error
- every strategy decodes with "-threads 1", and video seeks on the input
  ("-ss" before "-i")
- with real ffmpeg: images, videos and clips shorter than 1 s get a thumbnail;
  a broken video leaves no empty thumbnail behind
"""

import asyncio
import shutil
import subprocess

import pytest

import pythowncloud.thumbnails as thumbnails
from pythowncloud.config import settings

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


@pytest.fixture(autouse=True)
def fresh_semaphore(monkeypatch):
    monkeypatch.setattr(thumbnails, "_semaphore", None)
    monkeypatch.setattr(settings, "thumb_width", 64)


# ─── Timeout ───────────────────────────────────────────────────────────────


class HangingFfmpeg:
    """Stands in for create_subprocess_exec: starts a process that never finishes."""

    def __init__(self):
        self.procs = []
        self.calls = 0
        self._real = asyncio.create_subprocess_exec

    async def __call__(self, program, *args, **kwargs):
        self.calls += 1
        proc = await self._real("sleep", "60", **kwargs)
        self.procs.append(proc)
        return proc


def test_ffmpeg_that_hangs_is_killed_and_frees_its_slot(monkeypatch):
    monkeypatch.setattr(settings, "thumb_max_concurrent", 1)
    monkeypatch.setattr(settings, "thumb_ffmpeg_timeout_seconds", 0.3)
    hanging = HangingFfmpeg()
    monkeypatch.setattr(thumbnails.asyncio, "create_subprocess_exec", hanging)

    async def go():
        assert await thumbnails._run_ffmpeg(["-i", "in", "out"]) is False
        # The only slot is free again: a second call gets it and times out too,
        # instead of waiting for the first process forever.
        assert await asyncio.wait_for(thumbnails._run_ffmpeg(["-i", "in", "out"]), timeout=5) is False
        assert not thumbnails._get_semaphore().locked()

    asyncio.run(go())
    assert len(hanging.procs) == 2
    for proc in hanging.procs:
        assert proc.returncode is not None  # killed and reaped, not a zombie


def test_cancelled_caller_kills_ffmpeg(monkeypatch):
    monkeypatch.setattr(settings, "thumb_max_concurrent", 1)
    monkeypatch.setattr(settings, "thumb_ffmpeg_timeout_seconds", 60)
    hanging = HangingFfmpeg()
    monkeypatch.setattr(thumbnails.asyncio, "create_subprocess_exec", hanging)

    async def go():
        task = asyncio.create_task(thumbnails._run_ffmpeg(["-i", "in", "out"]))
        while not hanging.procs:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not thumbnails._get_semaphore().locked()

    asyncio.run(go())
    assert hanging.procs[0].returncode is not None  # killed and reaped, not left running


class ExitsAtDeadline:
    """A process that exits just as the timeout fires: kill() finds nothing to kill."""

    returncode = None

    async def communicate(self):
        await asyncio.sleep(60)

    def kill(self):
        raise ProcessLookupError

    async def wait(self):
        self.returncode = 0
        return 0


def test_ffmpeg_that_exits_at_the_deadline_is_not_an_error(monkeypatch):
    monkeypatch.setattr(settings, "thumb_ffmpeg_timeout_seconds", 0.1)

    async def fake_exec(*args, **kwargs):
        return ExitsAtDeadline()

    monkeypatch.setattr(thumbnails.asyncio, "create_subprocess_exec", fake_exec)

    async def go():
        assert await thumbnails._run_ffmpeg(["-i", "in", "out"]) is False
        assert not thumbnails._get_semaphore().locked()

    asyncio.run(go())


def test_timed_out_video_is_not_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "thumb_ffmpeg_timeout_seconds", 0.3)
    hanging = HangingFfmpeg()
    monkeypatch.setattr(thumbnails.asyncio, "create_subprocess_exec", hanging)
    dest = tmp_path / "thumbs" / "clip.mp4.webp"

    ok = asyncio.run(thumbnails.generate_thumbnail(tmp_path / "clip.mp4", dest, "mp4"))

    assert ok is False
    assert hanging.calls == 1
    assert not dest.exists()


# ─── Arguments ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("ext", ["jpg", "mp4", "mp3"])
def test_decoder_runs_single_threaded(tmp_path, ext):
    args = thumbnails._build_args(tmp_path / f"f.{ext}", tmp_path / "out.webp", ext)
    t = args.index("-threads")
    assert args[t + 1] == "1"
    assert t < args.index("-i")


def test_video_seeks_on_the_input(tmp_path):
    args = thumbnails._build_args(tmp_path / "f.mp4", tmp_path / "out.webp", "mp4")
    assert args.index("-ss") < args.index("-i")
    assert args[args.index("-ss") + 1] == "00:00:01"

    no_seek = thumbnails._build_args(tmp_path / "f.mp4", tmp_path / "out.webp", "mp4", seek=False)
    assert "-ss" not in no_seek
    assert no_seek.index("-threads") < no_seek.index("-i")


def test_unsupported_extension_has_no_args(tmp_path):
    assert thumbnails._build_args(tmp_path / "f.txt", tmp_path / "out.webp", "txt") is None


# ─── Real ffmpeg ───────────────────────────────────────────────────────────


def _make_video(path, seconds):
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-f", "lavfi",
            "-i", "testsrc=size=160x120:rate=10", "-t", str(seconds),
            "-pix_fmt", "yuv420p", "-y", str(path),
        ],
        check=True,
    )


@needs_ffmpeg
@pytest.mark.parametrize("seconds", [0.5, 3])
def test_video_gets_a_thumbnail(tmp_path, seconds):
    source = tmp_path / "clip.mp4"
    _make_video(source, seconds)
    dest = tmp_path / "thumbs" / "clip.mp4.webp"

    assert asyncio.run(thumbnails.generate_thumbnail(source, dest, "mp4")) is True
    assert dest.stat().st_size > 0


@needs_ffmpeg
def test_image_gets_a_thumbnail(tmp_path):
    source = tmp_path / "photo.png"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120",
         "-frames:v", "1", "-y", str(source)],
        check=True,
    )
    dest = tmp_path / "thumbs" / "photo.png.webp"

    assert asyncio.run(thumbnails.generate_thumbnail(source, dest, "png")) is True
    assert dest.stat().st_size > 0


@needs_ffmpeg
def test_broken_video_leaves_no_thumbnail(tmp_path):
    source = tmp_path / "broken.mp4"
    source.write_bytes(b"not a video" * 100)
    dest = tmp_path / "thumbs" / "broken.mp4.webp"

    assert asyncio.run(thumbnails.generate_thumbnail(source, dest, "mp4")) is False
    assert not dest.exists()
