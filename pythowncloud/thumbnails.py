"""
Thumbnail generation and caching for images, videos, and audio files.
Supports WebP output with configurable dimensions and quality.
"""

import asyncio
import contextlib
import logging
import math
import re
import shutil
import time
from collections import deque
from pathlib import Path

from cachetools import TTLCache

from pythowncloud.config import settings
from pythowncloud.domain.repositories import ThumbnailResult

logger = logging.getLogger(__name__)

# ─── Extension Constants (single source of truth) ───────────────────────────

IMAGE_EXTENSIONS = frozenset({"jpg", "jpeg", "png", "gif", "webp", "heic", "bmp", "tiff"})
VIDEO_EXTENSIONS = frozenset({"mp4", "mov", "avi", "mkv", "webm"})
AUDIO_EXTENSIONS = frozenset({"mp3", "flac", "aac", "ogg"})
THUMBABLE_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS | AUDIO_EXTENSIONS

# ─── Module state ──────────────────────────────────────────────────────────

# NOTE: resolved from settings on every use (not frozen at import), so a
# relocated thumbnails dir (POC_THUMBNAILS_DIR) or a test override takes effect.

# Caps ffmpeg processes; the server swaps in slots shared by all workers (use_slots)
_slots = None
_thumb_exists_cache: TTLCache[str, bool] = TTLCache(
    maxsize=4096, ttl=settings.thumb_cache_ttl
)

# ─── Burst detection state ──────────────────────────────────────────────────

_upload_timestamps: deque[float] = deque()
_burst_active: bool = False
_last_upload_time: float = 0.0


def use_slots(slots) -> None:
    """Cap ffmpeg with these slots (coordination.LocalSlots or FileSlots)."""
    global _slots
    _slots = slots


def _get_slots():
    """The ffmpeg slots: thumb_max_concurrent in this process unless set (lazy init)."""
    global _slots
    if _slots is None:
        from pythowncloud.infrastructure.coordination import LocalSlots

        _slots = LocalSlots(settings.thumb_max_concurrent)
    return _slots


# ─── Path resolution ───────────────────────────────────────────────────────

def thumb_path_for(rel_path: str) -> Path:
    """Given 'photos/2026/sunset.jpg', return Path('<thumbnails>/photos/2026/sunset.jpg.webp')."""
    return settings.thumbnails_path / (rel_path + ".webp")


def is_thumbable(extension: str | None) -> bool:
    """Check if the extension supports thumbnail generation."""
    return extension is not None and extension.lower() in THUMBABLE_EXTENSIONS


# ─── ffmpeg execution ──────────────────────────────────────────────────────

async def _ffmpeg(args: list[str]) -> tuple[int | None, str]:
    """Run ffmpeg with semaphore-limited concurrency.

    Returns ffmpeg's exit code (None if it timed out) and its stderr. The
    caller logs failures: it knows which file it was working on. ffmpeg gets
    settings.thumb_ffmpeg_timeout_seconds to finish: a process that runs
    longer (a broken or unusual file) is killed and reaped, so it can't hold
    a semaphore slot for good. The same happens if the caller is cancelled
    (shutdown, a cancelled scan), so no ffmpeg outlives the call.
    """
    async with _get_slots().slot():
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=settings.thumb_ffmpeg_timeout_seconds
            )
        except asyncio.TimeoutError:
            logger.warning(
                "ffmpeg timed out after %ss, killing it: %s",
                settings.thumb_ffmpeg_timeout_seconds,
                _input_of(args),
            )
            return None, ""
        finally:
            if proc.returncode is None:
                # Timed out or cancelled. ffmpeg may exit at that very moment:
                # then there is nothing to kill.
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
        stderr_text = stderr.decode(errors="replace")
        if proc.returncode != 0:
            logger.debug("ffmpeg full stderr for %s:\n%s", _input_of(args), stderr_text)
        return proc.returncode, stderr_text


def _input_of(args: list[str]) -> str:
    """The file ffmpeg reads (the argument after -i)."""
    try:
        return args[args.index("-i") + 1]
    except (ValueError, IndexError):
        return "(no input)"


async def _run_ffmpeg(args: list[str]) -> bool:
    """Run ffmpeg (see _ffmpeg). Returns True on success."""
    rc, _ = await _ffmpeg(args)
    return rc == 0


def _has_stream(stderr: str, kind: str) -> bool:
    """Whether ffmpeg's input report lists a stream of this kind ("Audio", "Video").

    The lines look like "  Stream #0:1[0x2](und): Video: mjpeg ... (attached pic)".
    """
    return re.search(rf"^\s*Stream #\d+:\d+.*?: {kind}:", stderr, re.MULTILINE) is not None


def _is_audio_without_cover(stderr: str) -> bool:
    """ffmpeg read the file's sound but found no picture (cover art) to scale.

    A file ffmpeg can't read lists no streams at all: that is a failure.
    """
    return _has_stream(stderr, "Audio") and not _has_stream(stderr, "Video")


def _last_line(stderr: str) -> str:
    lines = stderr.strip().splitlines()
    return lines[-1] if lines else "(no output)"


def _output_args(dest: Path) -> list[str]:
    """Scale, encode and write options shared by every strategy."""
    return [
        "-vf",
        f"scale={settings.thumb_width}:-1:flags=lanczos",
        "-quality",
        str(settings.thumb_quality),
        "-y",
        str(dest),
    ]


def _build_args(source: Path, dest: Path, ext: str, seek: bool = True) -> list[str] | None:
    """ffmpeg arguments for one thumbnail, or None if the extension isn't supported.

    "-threads 1" goes before "-i" so it limits the decoder: a thumbnail decodes
    one frame, and every decoder thread allocates its own frames (memory that a
    600 MB container on a Pi can't spare). For video, "-ss" also goes before
    "-i" (input seek), so ffmpeg jumps near second 1 instead of decoding
    everything up to it. seek=False drops it, for clips shorter than that.
    """
    decode = ["-threads", "1"]
    if ext in IMAGE_EXTENSIONS:
        return [*decode, "-i", str(source), *_output_args(dest)]
    if ext in VIDEO_EXTENSIONS:
        position = ["-ss", "00:00:01"] if seek else []
        return [*decode, *position, "-i", str(source), "-frames:v", "1", *_output_args(dest)]
    if ext in AUDIO_EXTENSIONS:
        # Best-effort: extract embedded cover art
        return [*decode, "-i", str(source), "-an", *_output_args(dest)]
    return None


def _is_empty(source: Path) -> bool:
    try:
        return source.stat().st_size == 0
    except OSError:
        return False  # let ffmpeg report what is wrong


def _has_output(dest: Path) -> bool:
    try:
        return dest.stat().st_size > 0
    except OSError:
        return False


async def generate_thumbnail(
    source: Path, dest: Path, extension: str
) -> ThumbnailResult:
    """Generate a WebP thumbnail. Dispatches to image/video/audio strategy.

    NONE when there is nothing to show (audio without cover art): that is
    not a failure and is not logged as one. A failure logs one warning that
    names the file.
    """
    ext = extension.lower()
    args = _build_args(source, dest, ext)
    if args is None:
        return ThumbnailResult.NONE
    if _is_empty(source):
        # An empty file (an upload that never got its bytes) has no picture;
        # ffmpeg would only fail with "Invalid data found when processing input"
        logger.debug("%s is empty, no thumbnail", source)
        return ThumbnailResult.NONE
    dest.parent.mkdir(parents=True, exist_ok=True)

    rc, stderr = await _ffmpeg(args)
    if rc == 0 and _has_output(dest):
        return ThumbnailResult.MADE
    if ext in VIDEO_EXTENSIONS and rc is not None:
        # Seeking past the end of a clip shorter than 1 s yields no frame
        # (ffmpeg fails and leaves an empty file): take the first frame instead.
        # Not after a timeout: that file would most likely time out again.
        rc, stderr = await _ffmpeg(_build_args(source, dest, ext, seek=False))
        if rc == 0 and _has_output(dest):
            return ThumbnailResult.MADE
    dest.unlink(missing_ok=True)
    if ext in AUDIO_EXTENSIONS and rc is not None and _is_audio_without_cover(stderr):
        logger.debug("No cover art in %s, no thumbnail", source)
        return ThumbnailResult.NONE
    if rc is not None:  # a timeout has been logged already
        logger.warning(
            "Thumbnail failed for %s (ffmpeg rc=%d): %s", source, rc, _last_line(stderr)
        )
    return ThumbnailResult.FAILED


# ─── Burst detection ───────────────────────────────────────────────────────

def record_upload() -> None:
    """Record that an upload just happened. Call from PUT handlers."""
    global _burst_active, _last_upload_time
    now = time.monotonic()
    _last_upload_time = now
    _upload_timestamps.append(now)

    # Trim timestamps outside the window
    cutoff = now - settings.thumb_burst_window_seconds
    while _upload_timestamps and _upload_timestamps[0] < cutoff:
        _upload_timestamps.popleft()

    # Check threshold
    # Uploads spread over the workers, and each counts only its own share
    threshold = math.ceil(settings.thumb_burst_threshold / settings.workers)
    if len(_upload_timestamps) >= threshold:
        if not _burst_active:
            logger.info(
                "Bulk upload detected (%d uploads in %ds) — deferring thumbnail generation",
                len(_upload_timestamps),
                settings.thumb_burst_window_seconds,
            )
        _burst_active = True


def should_defer_thumbnail() -> bool:
    """Return True if thumbnail generation should be skipped for this upload."""
    global _burst_active
    if not _burst_active:
        return False

    # Check if cooldown has elapsed since last upload
    now = time.monotonic()
    if now - _last_upload_time > settings.thumb_burst_cooldown_seconds:
        logger.info(
            "Bulk upload burst ended (%.0fs idle) — resuming inline thumbnails",
            now - _last_upload_time,
        )
        _burst_active = False
        return False

    return True


def is_burst_active() -> bool:
    """Check if a burst is currently active (for monitoring)."""
    return _burst_active


# ─── High-level API ───────────────────────────────────────────────────────

async def ensure_thumbnail(rel_path: str, extension: str) -> Path | None:
    """
    Return the thumbnail Path if it exists or can be generated. None on failure.
    Checks the TTLCache first, then disk, then generates.
    """
    # Check cache
    cached = _thumb_exists_cache.get(rel_path)
    if cached is True:
        tp = thumb_path_for(rel_path)
        if tp.exists():
            return tp
        _thumb_exists_cache.pop(rel_path, None)

    # Check disk
    tp = thumb_path_for(rel_path)
    if tp.exists():
        _thumb_exists_cache[rel_path] = True
        return tp

    # Check source exists
    source = Path(settings.storage_path) / rel_path
    if not source.exists():
        _thumb_exists_cache[rel_path] = False
        return None

    # Skip large files during scan
    try:
        if source.stat().st_size > settings.thumb_max_source_bytes:
            _thumb_exists_cache[rel_path] = False
            return None
    except OSError:
        return None

    # Generate
    ok = await generate_thumbnail(source, tp, extension) is ThumbnailResult.MADE
    _thumb_exists_cache[rel_path] = ok
    return tp if ok else None


def thumbnail_exists(rel_path: str) -> bool:
    """Synchronous check with TTLCache + disk fallback (for template annotation)."""
    cached = _thumb_exists_cache.get(rel_path)
    if cached is not None:
        return cached
    exists = thumb_path_for(rel_path).exists()
    _thumb_exists_cache[rel_path] = exists
    return exists


def invalidate_thumbnail(rel_path: str) -> None:
    """Remove thumbnail file and clear its cache entry."""
    _thumb_exists_cache.pop(rel_path, None)
    tp = thumb_path_for(rel_path)
    if tp.exists():
        tp.unlink(missing_ok=True)


def invalidate_cache_for_directory(dir_path: str) -> None:
    """Remove all cache entries whose keys start with dir_path/."""
    prefix = dir_path + "/" if dir_path else ""
    keys_to_remove = [k for k in _thumb_exists_cache if k.startswith(prefix)]
    for k in keys_to_remove:
        _thumb_exists_cache.pop(k, None)


def remove_thumbnail_tree(dir_rel_path: str) -> None:
    """Delete the thumbnails of everything under a deleted directory.

    Blocking (rmtree): call it through asyncio.to_thread(). Never removes the
    thumbnails root itself. Clear the exists-cache separately, on the event
    loop, with invalidate_cache_for_directory().
    """
    if dir_rel_path in ("", "."):
        return
    root = settings.thumbnails_path.resolve()
    tree = (root / dir_rel_path).resolve()
    if tree == root or not tree.is_relative_to(root):
        return
    shutil.rmtree(tree, ignore_errors=True)


def move_thumbnail(source_rel_path: str, dest_rel_path: str) -> None:
    """Move a thumbnail file from source to destination and update cache."""
    # Remove source from cache
    _thumb_exists_cache.pop(source_rel_path, None)

    source_thumb = thumb_path_for(source_rel_path)
    dest_thumb = thumb_path_for(dest_rel_path)

    # Create parent dirs for destination if needed
    dest_thumb.parent.mkdir(parents=True, exist_ok=True)

    # Move the file if it exists
    if source_thumb.exists():
        source_thumb.rename(dest_thumb)
        logger.debug(f"Moved thumbnail from {source_thumb} to {dest_thumb}")

    # Update cache: mark destination as existing (if source existed)
    if source_thumb.exists() or dest_thumb.exists():
        _thumb_exists_cache[dest_rel_path] = dest_thumb.exists()


def move_thumbnail_tree(source_rel_path: str, dest_rel_path: str) -> None:
    """Move the thumbnails of everything under a moved directory.

    Blocking (rename, mkdir): call it through asyncio.to_thread(). Clear the
    exists-cache separately, on the event loop, with
    invalidate_cache_for_directory() for both paths.
    """
    if source_rel_path in ("", ".") or dest_rel_path in ("", "."):
        return
    root = settings.thumbnails_path.resolve()
    source = (root / source_rel_path).resolve()
    dest = (root / dest_rel_path).resolve()
    for tree in (source, dest):
        if tree == root or not tree.is_relative_to(root):
            return
    if not source.is_dir():
        return
    if dest.exists():
        # Thumbnails of whatever was at dest before belong to deleted files
        shutil.rmtree(dest, ignore_errors=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    source.rename(dest)
