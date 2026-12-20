"""
Upload thumbnails in the background, so uploads aren't held up by ffmpeg:

- an upload answers before its thumbnail is made; the queue makes it once no
  upload has arrived for thumb_idle_seconds
- a file uploaded twice is made once; deleted files are dropped from the
  queue and moved ones wait under their new path; a full queue drops the
  oldest; a failure doesn't stop the queue
- the upload clock: per process, or shared by the workers through a file, and
  marked by every staged write (a long upload counts as activity)
- ffmpeg runs under "nice -n thumb_nice"
"""

import asyncio

import pytest
from fastapi.testclient import TestClient

import pythowncloud.thumbnails as thumbnails
from pythowncloud.config import settings
from pythowncloud.domain.events import EntryDeleted, EntryMoved, FileStored
from pythowncloud.infrastructure.coordination import FileUploadClock, LocalUploadClock
from pythowncloud.infrastructure.events.thumbnails import ThumbnailQueue, thumbnail_subscriber

API_KEY = "thumbnail-queue-key"


class FakeClock:
    def __init__(self, idle: float = float("inf")) -> None:
        self.idle = idle
        self.marks = 0

    def mark(self) -> None:
        self.marks += 1
        self.idle = 0.0

    def idle_for(self) -> float:
        return self.idle


@pytest.fixture
def made(monkeypatch):
    """Paths the queue made a thumbnail for, in order."""
    calls = []

    async def fake_ensure(path, ext):
        calls.append(path)

    monkeypatch.setattr(thumbnails, "ensure_thumbnail", fake_ensure)
    monkeypatch.setattr(settings, "thumb_idle_seconds", 0)
    return calls


def _run(queue: ThumbnailQueue, body, workers: int = 1):
    async def go():
        queue.start(workers)
        try:
            await body()
        finally:
            await queue.stop()

    asyncio.run(go())


# ─── The queue ───────────────────────────────────────────────────────────────


def test_waits_until_uploads_go_quiet(made, monkeypatch):
    monkeypatch.setattr(settings, "thumb_idle_seconds", 0.2)
    clock = FakeClock(idle=0.0)
    queue = ThumbnailQueue(clock)

    async def body():
        queue.add("a.jpg", "jpg")
        await asyncio.sleep(0.3)
        assert made == []  # an upload arrived "just now"
        clock.idle = 10.0
        await asyncio.wait_for(queue.wait_empty(), 2)
        assert made == ["a.jpg"]

    _run(queue, body)


def test_a_file_uploaded_twice_is_made_once(made):
    queue = ThumbnailQueue(FakeClock())
    queue.add("a.jpg", "jpg")
    queue.add("b.jpg", "jpg")
    queue.add("a.jpg", "jpg")

    async def body():
        await asyncio.wait_for(queue.wait_empty(), 2)

    _run(queue, body)
    assert made == ["b.jpg", "a.jpg"]


def test_deleted_files_are_dropped_and_moved_ones_follow(made, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "thumbnails_dir", str(tmp_path))
    queue = ThumbnailQueue(FakeClock())
    subscriber = thumbnail_subscriber(queue)

    async def body():
        for path in ("gone.jpg", "album/a.jpg", "album/sub/b.jpg", "trip/c.jpg", "moved.jpg"):
            queue.add(path, "jpg")
        await subscriber(EntryDeleted("gone.jpg", is_dir=False))
        await subscriber(EntryDeleted("trip", is_dir=True))
        await subscriber(EntryMoved("album", "2026/album", is_dir=True))
        await subscriber(EntryMoved("moved.jpg", "new.JPG", is_dir=False))
        assert list(queue._pending.items()) == [
            ("2026/album/a.jpg", "jpg"),
            ("2026/album/sub/b.jpg", "jpg"),
            ("new.JPG", "jpg"),
        ]

    # Not started: nothing is made while the events are applied
    asyncio.run(body())
    assert made == []


def test_a_folder_named_like_a_prefix_is_not_touched():
    queue = ThumbnailQueue(FakeClock())
    queue.add("album2/a.jpg", "jpg")
    queue.discard("album")
    queue.move("album", "x")
    assert "album2/a.jpg" in queue


def test_full_queue_drops_the_oldest(made, monkeypatch):
    monkeypatch.setattr(settings, "thumb_queue_max", 2)
    queue = ThumbnailQueue(FakeClock())
    for name in ("1.jpg", "2.jpg", "3.jpg"):
        queue.add(name, "jpg")
    assert list(queue._pending) == ["2.jpg", "3.jpg"]


def test_a_failure_does_not_stop_the_queue(monkeypatch, caplog):
    monkeypatch.setattr(settings, "thumb_idle_seconds", 0)
    made = []

    async def flaky(path, ext):
        if path == "bad.jpg":
            raise OSError("disk full")
        made.append(path)

    monkeypatch.setattr(thumbnails, "ensure_thumbnail", flaky)
    queue = ThumbnailQueue(FakeClock())
    queue.add("bad.jpg", "jpg")
    queue.add("good.jpg", "jpg")

    async def body():
        await asyncio.wait_for(queue.wait_empty(), 2)

    with caplog.at_level("WARNING"):
        _run(queue, body)
    assert made == ["good.jpg"]
    assert "Thumbnail for bad.jpg failed" in caplog.text


def test_stored_files_mark_the_clock_and_only_media_is_queued(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "thumbnails_dir", str(tmp_path))
    clock = FakeClock()
    queue = ThumbnailQueue(clock)
    subscriber = thumbnail_subscriber(queue)

    asyncio.run(subscriber(FileStored("notes.txt")))
    asyncio.run(subscriber(FileStored("p.JPG")))
    assert clock.marks == 2
    assert list(queue._pending.items()) == [("p.JPG", "jpg")]


def test_stop_cancels_a_thumbnail_in_progress(monkeypatch):
    monkeypatch.setattr(settings, "thumb_idle_seconds", 0)
    started = []

    async def slow(path, ext):
        started.append(path)
        await asyncio.sleep(3600)

    monkeypatch.setattr(thumbnails, "ensure_thumbnail", slow)
    queue = ThumbnailQueue(FakeClock())

    async def go():
        queue.start(1)
        queue.add("a.mp4", "mp4")
        while not started:
            await asyncio.sleep(0.01)
        await asyncio.wait_for(queue.stop(), 2)

    asyncio.run(go())
    assert len(queue) == 0


# ─── Upload clocks ───────────────────────────────────────────────────────────


def test_local_clock():
    clock = LocalUploadClock()
    assert clock.idle_for() == float("inf")
    clock.mark()
    assert 0 <= clock.idle_for() < 1


def test_file_clock_is_shared_by_processes(tmp_path):
    path = tmp_path / "locks" / "last-upload"
    reader, writer = FileUploadClock(path), FileUploadClock(path)
    assert reader.idle_for() == float("inf")
    writer.mark()
    assert 0 <= reader.idle_for() < 1


def test_every_staged_write_marks_the_clock(monkeypatch, tmp_path):
    from pythowncloud.infrastructure.repositories.local_staging import LocalStaging

    monkeypatch.setattr(settings, "tus_upload_dir", str(tmp_path))
    marks = []

    async def go():
        async with LocalStaging(on_write=lambda: marks.append(1)).open() as staged:
            await staged.write(b"a")
            await staged.write(b"b")

    asyncio.run(go())
    assert len(marks) == 3  # opening, then each write


# ─── nice ────────────────────────────────────────────────────────────────────


def test_ffmpeg_runs_under_nice(monkeypatch):
    monkeypatch.setattr(thumbnails, "_slots", None)
    seen = []

    async def fake_exec(*argv, **kwargs):
        seen.append(argv)
        raise OSError("stop here")

    monkeypatch.setattr(thumbnails.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(settings, "thumb_nice", 19)
    with pytest.raises(OSError):
        asyncio.run(thumbnails._run_ffmpeg(["-i", "in", "out"]))
    monkeypatch.setattr(settings, "thumb_nice", 0)
    with pytest.raises(OSError):
        asyncio.run(thumbnails._run_ffmpeg(["-i", "in", "out"]))

    assert seen[0][:4] == ("nice", "-n", "19", "ffmpeg")
    assert seen[1][0] == "ffmpeg"


# ─── Over HTTP: the upload doesn't wait for its thumbnail ────────────────────


@pytest.fixture
def client(tmp_path, monkeypatch):
    import pythowncloud.infrastructure.fast_api as fast_api
    import pythowncloud.main as main

    async def no_startup_scan(container=None):
        return {}

    monkeypatch.setattr(settings, "storage_path", str(tmp_path / "data"))
    monkeypatch.setattr(settings, "db_path_dir", str(tmp_path / "db"))
    monkeypatch.setattr(settings, "thumbnails_dir", str(tmp_path / "thumbs"))
    monkeypatch.setattr(settings, "api_key", API_KEY)
    monkeypatch.setattr(settings, "thumb_idle_seconds", 0)
    monkeypatch.setattr(thumbnails, "_slots", None)
    monkeypatch.setattr(fast_api, "run_scan", no_startup_scan)
    (tmp_path / "data").mkdir()
    thumbnails._thumb_exists_cache.clear()
    with TestClient(main.app) as test_client:
        yield test_client


def test_upload_answers_while_its_thumbnail_is_being_made(client, monkeypatch):
    started = []

    async def stuck(source, dest, ext):
        started.append(dest)
        await asyncio.sleep(3600)  # cancelled when the client shuts down

    monkeypatch.setattr(thumbnails, "generate_thumbnail", stuck)
    queue = client.app.state.container.thumbnail_queue

    r = client.put("/files/p.jpg", content=b"jpeg", headers={"X-API-Key": API_KEY})

    assert r.status_code == 200
    for _ in range(200):
        if started:
            break
        client.portal.call(asyncio.sleep, 0.01)
    assert started and not started[0].exists()  # the thumbnail came after the response
    assert queue._busy == 1
