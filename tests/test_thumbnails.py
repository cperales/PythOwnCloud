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
- issue #44: audio without cover art has nothing to show (NONE, no warning),
  audio with cover art gets a thumbnail, and a failure logs one warning that
  names the source file; an empty file has nothing to show and runs no ffmpeg
"""

import asyncio
import shutil
import subprocess

import pytest

import pythowncloud.thumbnails as thumbnails
from pythowncloud.config import settings
from pythowncloud.domain.repositories import ThumbnailResult

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


@pytest.fixture(autouse=True)
def fresh_semaphore(monkeypatch):
    monkeypatch.setattr(thumbnails, "_slots", None)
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
        assert not thumbnails._get_slots().locked()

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
        assert not thumbnails._get_slots().locked()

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
        assert not thumbnails._get_slots().locked()

    asyncio.run(go())


def test_timed_out_video_is_not_retried(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(settings, "thumb_ffmpeg_timeout_seconds", 0.3)
    hanging = HangingFfmpeg()
    monkeypatch.setattr(thumbnails.asyncio, "create_subprocess_exec", hanging)
    dest = tmp_path / "thumbs" / "clip.mp4.webp"

    with caplog.at_level("WARNING", logger="pythowncloud.thumbnails"):
        result = asyncio.run(thumbnails.generate_thumbnail(tmp_path / "clip.mp4", dest, "mp4"))

    assert result is ThumbnailResult.FAILED
    assert hanging.calls == 1
    assert not dest.exists()
    # One warning, naming the source rather than the thumbnail being written
    [warning] = [r.getMessage() for r in caplog.records]
    assert "timed out" in warning
    assert str(tmp_path / "clip.mp4") in warning and ".webp" not in warning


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
def test_video_gets_a_thumbnail(tmp_path, seconds, caplog):
    source = tmp_path / "clip.mp4"
    _make_video(source, seconds)
    dest = tmp_path / "thumbs" / "clip.mp4.webp"

    with caplog.at_level("WARNING", logger="pythowncloud.thumbnails"):
        result = asyncio.run(thumbnails.generate_thumbnail(source, dest, "mp4"))

    assert result is ThumbnailResult.MADE
    assert dest.stat().st_size > 0
    assert caplog.records == []  # a short clip's first, seeking try is no failure


@needs_ffmpeg
def test_image_gets_a_thumbnail(tmp_path):
    source = tmp_path / "photo.png"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120",
         "-frames:v", "1", "-y", str(source)],
        check=True,
    )
    dest = tmp_path / "thumbs" / "photo.png.webp"

    assert asyncio.run(thumbnails.generate_thumbnail(source, dest, "png")) is ThumbnailResult.MADE
    assert dest.stat().st_size > 0


@needs_ffmpeg
def test_broken_video_leaves_no_thumbnail_and_names_the_file(tmp_path, caplog):
    source = tmp_path / "broken.mp4"
    source.write_bytes(b"not a video" * 100)
    dest = tmp_path / "thumbs" / "broken.mp4.webp"

    with caplog.at_level("WARNING", logger="pythowncloud.thumbnails"):
        result = asyncio.run(thumbnails.generate_thumbnail(source, dest, "mp4"))

    assert result is ThumbnailResult.FAILED
    assert not dest.exists()
    [warning] = [r.getMessage() for r in caplog.records]  # one for both tries
    assert warning.startswith(f"Thumbnail failed for {source} (ffmpeg rc=")


def _make_flac(path, cover=None):
    """A 1 s FLAC (encoder built into ffmpeg), with cover as its attached picture."""
    picture = (
        ["-i", str(cover), "-map", "0", "-map", "1", "-c:v", "png",
         "-disposition:v", "attached_pic"]
        if cover else []
    )
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1",
         *picture, "-c:a", "flac", "-y", str(path)],
        check=True,
    )


@needs_ffmpeg
def test_audio_without_cover_art_has_nothing_to_show(tmp_path, caplog):
    source = tmp_path / "song.flac"
    _make_flac(source)
    dest = tmp_path / "thumbs" / "song.flac.webp"

    with caplog.at_level("WARNING", logger="pythowncloud.thumbnails"):
        result = asyncio.run(thumbnails.generate_thumbnail(source, dest, "flac"))

    assert result is ThumbnailResult.NONE
    assert not dest.exists()
    assert caplog.records == []


@needs_ffmpeg
def test_audio_with_cover_art_gets_a_thumbnail(tmp_path):
    cover = tmp_path / "cover.png"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x160",
         "-frames:v", "1", "-y", str(cover)],
        check=True,
    )
    source = tmp_path / "song.flac"
    _make_flac(source, cover=cover)
    dest = tmp_path / "thumbs" / "song.flac.webp"

    assert asyncio.run(thumbnails.generate_thumbnail(source, dest, "flac")) is ThumbnailResult.MADE
    assert dest.stat().st_size > 0


@pytest.mark.parametrize("ext", ["jpg", "mp4", "mp3"])
def test_empty_file_has_nothing_to_show(tmp_path, monkeypatch, caplog, ext):
    async def no_ffmpeg(*args, **kwargs):
        raise AssertionError("ffmpeg must not run on an empty file")

    monkeypatch.setattr(thumbnails.asyncio, "create_subprocess_exec", no_ffmpeg)
    source = tmp_path / f"empty.{ext}"
    source.write_bytes(b"")
    dest = tmp_path / "thumbs" / f"empty.{ext}.webp"

    with caplog.at_level("WARNING", logger="pythowncloud.thumbnails"):
        result = asyncio.run(thumbnails.generate_thumbnail(source, dest, ext))

    assert result is ThumbnailResult.NONE
    assert not dest.exists()
    assert caplog.records == []


@needs_ffmpeg
def test_broken_audio_is_a_failure(tmp_path, caplog):
    """No streams at all is a failure, not "no cover art" (ffmpeg can't read it)."""
    source = tmp_path / "broken.mp3"
    source.write_bytes(b"not audio" * 100)
    dest = tmp_path / "thumbs" / "broken.mp3.webp"

    with caplog.at_level("WARNING", logger="pythowncloud.thumbnails"):
        result = asyncio.run(thumbnails.generate_thumbnail(source, dest, "mp3"))

    assert result is ThumbnailResult.FAILED
    assert str(source) in caplog.text


AUDIO_LINE = "  Stream #0:0: Audio: mp3 (mp3float), 44100 Hz, stereo, fltp, 320 kb/s"


@pytest.mark.parametrize(
    ("streams", "expected"),
    [
        ([AUDIO_LINE], True),
        ([AUDIO_LINE, "  Stream #0:1[0x2](und): Video: mjpeg (Baseline), yuvj420p, 600x600 (attached pic)"], False),
        ([AUDIO_LINE, "  Stream #0:1: Video: png, rgb24(pc), 160x160, 90k tbr (attached pic)"], False),
        ([], False),  # unreadable: "Invalid data found when processing input"
    ],
)
def test_audio_without_cover_detection(streams, expected):
    report = "\n".join(["Input #0, mp3, from 'x':", *streams, "Error opening output files"])
    assert thumbnails._is_audio_without_cover(report) is expected
