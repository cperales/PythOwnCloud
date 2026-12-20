"""State the workers share: upload and ffmpeg slots, the scan, cleanup, multipart
metadata, and when the last upload arrived.

With one worker (``POC_WORKERS=1``, the default) everything stays in the
process, as before. With several, the server uses lock files in
``settings.lock_path``: ``fcntl.flock`` locks belong to an open file, so they
work between processes and between two opens in one process, and the kernel
drops them when the holder dies. The lock dir must be on a local filesystem.
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import struct
import time
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator, Iterator, Protocol


def _try_flock(path: Path) -> int | None:
    """An fd holding an exclusive lock on path, or None if someone else holds it."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


# ─── Slots: a counting semaphore ─────────────────────────────────────────────

class Slots(Protocol):
    def slot(self, timeout: float | None = None): ...


class LocalSlots:
    """n slots in this process."""

    def __init__(self, n: int) -> None:
        self._sem = asyncio.Semaphore(n)

    def locked(self) -> bool:
        return self._sem.locked()

    @asynccontextmanager
    async def slot(self, timeout: float | None = None) -> AsyncIterator[None]:
        """Hold one slot; raise TimeoutError if none frees up within timeout."""
        await asyncio.wait_for(self._sem.acquire(), timeout)
        try:
            yield
        finally:
            self._sem.release()


class FileSlots:
    """n slots shared by every process: lock files ``<name>.0`` … ``<name>.{n-1}``."""

    def __init__(self, lock_dir: Path, name: str, n: int) -> None:
        self._paths = [lock_dir / f"{name}.{i}" for i in range(n)]

    def _try_any(self) -> int | None:
        for path in self._paths:
            fd = _try_flock(path)
            if fd is not None:
                return fd
        return None

    @asynccontextmanager
    async def slot(self, timeout: float | None = None) -> AsyncIterator[None]:
        deadline = None if timeout is None else time.monotonic() + timeout
        delay = 0.05
        while (fd := self._try_any()) is None:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError()
            wait = delay if deadline is None else min(delay, max(0.0, deadline - time.monotonic()))
            await asyncio.sleep(wait)
            delay = min(delay * 2, 0.25)
        try:
            yield
        finally:
            os.close(fd)  # closing the file drops the lock


# ─── Scan: at most one at a time, and its last result ───────────────────────

class LocalScanState:
    def __init__(self) -> None:
        self.running = False
        self.last: dict | None = None

    def try_start(self) -> bool:
        if self.running:
            return False
        self.running = True
        return True

    def finish(self, result: dict) -> None:
        # Recorded before the flag clears, so "idle" always comes with this scan's result
        self.last = result
        self.running = False

    def reset(self) -> None:
        self.running = False
        self.last = None


class FileScanState:
    """The scan holds ``scan.lock`` while it runs; its result goes to ``last-scan.json``."""

    def __init__(self, lock_dir: Path) -> None:
        self._lock = lock_dir / "scan.lock"
        self._last = lock_dir / "last-scan.json"
        self._fd: int | None = None

    def try_start(self) -> bool:
        if self._fd is not None:
            return False
        self._fd = _try_flock(self._lock)
        return self._fd is not None

    @property
    def running(self) -> bool:
        if self._fd is not None:
            return True
        fd = _try_flock(self._lock)
        if fd is None:
            return True
        os.close(fd)
        return False

    @property
    def last(self) -> dict | None:
        try:
            return json.loads(self._last.read_text())
        except (FileNotFoundError, ValueError):
            return None

    def finish(self, result: dict) -> None:
        try:
            temp = self._last.with_name(f".last-scan.{os.getpid()}.tmp")
            temp.write_text(json.dumps(result))
            os.replace(temp, self._last)
        finally:
            self._release()

    def _release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def reset(self) -> None:
        # The last result stays: another worker may have just written it
        self._release()


# ─── Exclusive jobs and the multipart metadata lock ──────────────────────────

@contextmanager
def _local_exclusive(name: str) -> Iterator[bool]:
    yield True


class FileMutex:
    """An asyncio lock in this process, then a flock between processes."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._local = asyncio.Lock()

    def _acquire(self) -> int:
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except BaseException:
            os.close(fd)
            raise
        return fd

    async def __aenter__(self) -> None:
        await self._local.acquire()
        try:
            self._fd = await asyncio.to_thread(self._acquire)
        except BaseException:
            self._local.release()
            raise

    async def __aexit__(self, *exc) -> None:
        os.close(self._fd)
        self._local.release()


# ─── Upload clock: when the last upload arrived ──────────────────────────────

class LocalUploadClock:
    """The last upload of this process."""

    def __init__(self) -> None:
        self._last: float | None = None

    def mark(self) -> None:
        self._last = time.monotonic()

    def idle_for(self) -> float:
        """Seconds since the last upload (infinity if none yet)."""
        if self._last is None:
            return float("inf")
        return time.monotonic() - self._last


class FileUploadClock:
    """The last upload of any process: its wall-clock time in a file (8 bytes).

    Wall-clock rather than monotonic, since the processes compare it; a clock
    step only makes one wait shorter or longer.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fd: int | None = None

    def _file(self) -> int:
        if self._fd is None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        return self._fd

    def mark(self) -> None:
        os.pwrite(self._file(), struct.pack("<d", time.time()), 0)

    def idle_for(self) -> float:
        """Seconds since the last upload in any process (infinity if none yet)."""
        raw = os.pread(self._file(), 8, 0)
        if len(raw) < 8:
            return float("inf")
        return max(0.0, time.time() - struct.unpack("<d", raw)[0])


@dataclass
class Coordination:
    upload_slots: Slots
    ffmpeg_slots: Slots
    scan: LocalScanState | FileScanState
    exclusive: object  # name -> context manager yielding whether this process got the job
    multipart_lock: FileMutex | None = None  # None: the store's own per-upload locks
    lock_dir: Path | None = None
    upload_clock: LocalUploadClock | FileUploadClock = field(default_factory=LocalUploadClock)

    @classmethod
    def local(cls, upload_slots: int, ffmpeg_slots: int) -> "Coordination":
        return cls(
            upload_slots=LocalSlots(upload_slots),
            ffmpeg_slots=LocalSlots(ffmpeg_slots),
            scan=LocalScanState(),
            exclusive=_local_exclusive,
        )

    @classmethod
    def files(cls, lock_dir: Path, upload_slots: int, ffmpeg_slots: int) -> "Coordination":
        @contextmanager
        def exclusive(name: str) -> Iterator[bool]:
            fd = _try_flock(lock_dir / f"{name}.lock")
            try:
                yield fd is not None
            finally:
                if fd is not None:
                    os.close(fd)

        return cls(
            upload_slots=FileSlots(lock_dir, "upload-slot", upload_slots),
            ffmpeg_slots=FileSlots(lock_dir, "ffmpeg-slot", ffmpeg_slots),
            scan=FileScanState(lock_dir),
            exclusive=exclusive,
            multipart_lock=FileMutex(lock_dir / "multipart.lock"),
            lock_dir=lock_dir,
            upload_clock=FileUploadClock(lock_dir / "last-upload"),
        )
