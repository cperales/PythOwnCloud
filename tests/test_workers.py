"""Several uvicorn workers (issue #16): the state they share through lock files."""
from __future__ import annotations

import asyncio
import multiprocessing
import os
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from pythowncloud.domain.entities import FolderListing
from pythowncloud.infrastructure.coordination import (
    Coordination,
    FileMutex,
    FileScanState,
    FileSlots,
)
from pythowncloud.infrastructure.repositories.ttl_cache import SharedTTLListingCache

_ctx = multiprocessing.get_context("spawn")


# ─── Helpers run in child processes (module level, for spawn) ───────────────

def _hold_slot(lock_dir: str, ready, release) -> None:
    async def run():
        async with FileSlots(Path(lock_dir), "s", 1).slot(timeout=5):
            ready.set()
            await asyncio.to_thread(release.wait, 30)

    asyncio.run(run())


def _hold_slot_forever(lock_dir: str, ready) -> None:
    async def run():
        async with FileSlots(Path(lock_dir), "s", 1).slot(timeout=5):
            ready.set()
            await asyncio.sleep(60)

    asyncio.run(run())


def _hold_scan(lock_dir: str, ready, release) -> None:
    scan = FileScanState(Path(lock_dir))
    assert scan.try_start()
    ready.set()
    release.wait(30)
    scan.finish({"result": {"scanned": 7}})


def _save_parts(staging: str, upload_id: str, numbers: list[int]) -> None:
    os.environ["POC_TUS_UPLOAD_DIR"] = staging
    from pythowncloud.config import settings
    from pythowncloud.infrastructure.repositories.local_multipart import LocalMultipartStore
    from pythowncloud.infrastructure.repositories.local_staging import LocalStaging

    settings.tus_upload_dir = staging
    store = LocalMultipartStore(lock=FileMutex(Path(staging) / "locks" / "multipart.lock"))

    async def run():
        for n in numbers:
            async with LocalStaging().open() as staged:
                staged.write_sync(b"x" * n)
                await store.save_part(upload_id, n, staged)

    asyncio.run(run())


def _upsert_rows(db_dir: str, worker: int, count: int) -> None:
    os.environ["POC_DB_PATH_DIR"] = db_dir
    from pythowncloud import db
    from pythowncloud.config import settings

    settings.db_path_dir = db_dir

    async def run():
        await db.create_pool()
        await db.init_schema()
        for i in range(count):
            await db.upsert_file(
                path=f"w{worker}/f{i}.txt", filename=f"f{i}.txt", extension="txt",
                size=1, checksum="0" * 64, is_dir=False,
                modified_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            )
        await db.close_pool()

    asyncio.run(run())


# ─── FileSlots ───────────────────────────────────────────────────────────────

def test_file_slots_cap_holds_across_processes(tmp_path):
    ready, release = _ctx.Event(), _ctx.Event()
    child = _ctx.Process(target=_hold_slot, args=(str(tmp_path), ready, release))
    child.start()
    try:
        assert ready.wait(20)

        async def try_take():
            async with FileSlots(tmp_path, "s", 1).slot(timeout=0.2):
                pass

        with pytest.raises(TimeoutError):
            asyncio.run(try_take())
        release.set()
        child.join(10)
        asyncio.run(try_take())  # free again
    finally:
        release.set()
        child.join(10)


def test_file_slot_freed_when_holder_dies(tmp_path):
    ready = _ctx.Event()
    child = _ctx.Process(target=_hold_slot_forever, args=(str(tmp_path), ready))
    child.start()
    assert ready.wait(20)
    child.kill()
    child.join(10)

    async def take():
        async with FileSlots(tmp_path, "s", 1).slot(timeout=1):
            pass

    asyncio.run(take())


def test_file_slots_allow_n_at_once(tmp_path):
    slots = FileSlots(tmp_path, "s", 2)
    running = peak = 0

    async def job():
        nonlocal running, peak
        async with slots.slot(timeout=5):
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.05)
            running -= 1

    async def scenario():
        await asyncio.gather(*(job() for _ in range(6)))

    asyncio.run(scenario())
    assert peak == 2


# ─── Scan state ──────────────────────────────────────────────────────────────

def test_only_one_scan_across_processes(tmp_path):
    ready, release = _ctx.Event(), _ctx.Event()
    child = _ctx.Process(target=_hold_scan, args=(str(tmp_path), ready, release))
    child.start()
    try:
        assert ready.wait(20)
        here = FileScanState(tmp_path)
        assert here.running
        assert not here.try_start()
        release.set()
        child.join(10)
        assert not here.running
        assert here.last == {"result": {"scanned": 7}}
        assert here.try_start()
        here.finish({"result": {}})
        assert not here.running
    finally:
        release.set()
        child.join(10)


def test_exclusive_job_runs_in_one_holder(tmp_path):
    a, b = Coordination.files(tmp_path, 1, 1), Coordination.files(tmp_path, 1, 1)
    with a.exclusive("job") as first:
        with b.exclusive("job") as second:
            assert first and not second
    with b.exclusive("job") as again:
        assert again


# ─── Shared listing cache ────────────────────────────────────────────────────

def _listing() -> FolderListing:
    return FolderListing(path="")


def test_change_in_one_worker_clears_the_others(tmp_path):
    a, b = SharedTTLListingCache(tmp_path), SharedTTLListingCache(tmp_path)
    b.put("docs", _listing(), b.generation())
    assert b.get("docs") is not None

    a.invalidate("elsewhere/x.txt")

    assert b.get("docs") is None


def test_listing_read_before_a_change_elsewhere_is_not_stored(tmp_path):
    a, b = SharedTTLListingCache(tmp_path), SharedTTLListingCache(tmp_path)
    generation = b.generation()  # b starts reading the database
    a.invalidate("docs/new.txt")  # a writes meanwhile
    b.put("docs", _listing(), generation)
    assert b.get("docs") is None


def test_own_changes_keep_unrelated_entries(tmp_path):
    a = SharedTTLListingCache(tmp_path)
    a.put("photos", _listing(), a.generation())
    a.invalidate("docs/new.txt")
    assert a.get("photos") is not None


# ─── Multipart metadata ──────────────────────────────────────────────────────

def test_parts_saved_by_two_processes_are_all_recorded(tmp_path, monkeypatch):
    from pythowncloud.config import settings
    from pythowncloud.infrastructure.repositories.local_multipart import LocalMultipartStore

    monkeypatch.setattr(settings, "tus_upload_dir", str(tmp_path))
    (tmp_path / "locks").mkdir()
    upload_id = asyncio.run(LocalMultipartStore().create("big.bin"))

    children = [
        _ctx.Process(target=_save_parts, args=(str(tmp_path), upload_id, list(range(start, 41, 2))))
        for start in (1, 2)
    ]
    for child in children:
        child.start()
    for child in children:
        child.join(60)
        assert child.exitcode == 0

    parts = asyncio.run(LocalMultipartStore().parts(upload_id))
    assert sorted(parts) == list(range(1, 41))


# ─── SQLite with several writers ─────────────────────────────────────────────

def test_three_processes_write_the_database(tmp_path, monkeypatch):
    from pythowncloud import db
    from pythowncloud.config import settings

    # As python -m pythowncloud does before it starts the workers
    monkeypatch.setattr(settings, "db_path_dir", str(tmp_path))
    asyncio.run(db.prepare())

    children = [_ctx.Process(target=_upsert_rows, args=(str(tmp_path), w, 150)) for w in range(3)]
    try:
        for child in children:
            child.start()
        for child in children:
            child.join(120)
            assert child.exitcode == 0
    finally:
        for child in children:
            if child.is_alive():
                child.kill()

    import sqlite3

    with sqlite3.connect(tmp_path / ".pythowncloud.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 450


# ─── Launcher ────────────────────────────────────────────────────────────────

def test_launcher_passes_the_worker_count(monkeypatch):
    import uvicorn

    from pythowncloud import __main__ as launcher
    from pythowncloud.config import settings

    from pythowncloud import db

    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: calls.append((a, kw)))
    prepared = []

    async def prepare():
        prepared.append(True)

    monkeypatch.setattr(db, "prepare", prepare)
    monkeypatch.setattr(settings, "workers", 3)
    launcher.main()

    (args, kwargs), = calls
    assert args == ("pythowncloud.infrastructure.fast_api:create_server_app",)
    assert kwargs["factory"] is True
    assert kwargs["workers"] == 3
    assert prepared  # the database was set up before the workers started


def test_launcher_with_one_worker_leaves_the_database_alone(monkeypatch):
    import uvicorn

    from pythowncloud import __main__ as launcher
    from pythowncloud import db
    from pythowncloud.config import settings

    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: None)
    monkeypatch.setattr(db, "prepare", None)  # calling it would fail
    monkeypatch.setattr(settings, "workers", 1)
    launcher.main()


def test_settings_refuse_zero_workers(monkeypatch):
    from pydantic import ValidationError

    from pythowncloud.config import Settings

    monkeypatch.setenv("POC_WORKERS", "0")
    with pytest.raises(ValidationError):
        Settings()


# ─── End to end: python -m pythowncloud with two workers ─────────────────────

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def two_workers(tmp_path):
    storage, db_dir = tmp_path / "storage", tmp_path / "db"
    storage.mkdir()
    db_dir.mkdir()
    (storage / "seed.txt").write_text("seed")
    port = _free_port()
    env = {
        **os.environ,
        "POC_WORKERS": "2",
        "POC_HOST": "127.0.0.1",
        "POC_PORT": str(port),
        "POC_STORAGE_PATH": str(storage),
        "POC_DB_PATH_DIR": str(db_dir),
        "POC_API_KEY": "workers-key",
        "POC_LOGIN_PASSWORD_HASH": "unused",
        "POC_S3_SECRET_KEY": "unused",
        "POC_LOG_LEVEL": "WARNING",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "pythowncloud"], env=env, cwd=tmp_path,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                if httpx.get(f"{base}/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if proc.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError(proc.stderr.read().decode(errors="replace"))
            time.sleep(0.2)
        yield base, storage
    finally:
        proc.terminate()
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def test_two_workers_scan_once_and_list_fresh_entries(two_workers):
    base, storage = two_workers
    auth = {"X-API-Key": "workers-key"}

    # A new connection per request, so the requests spread over both workers
    auth = {**auth, "Connection": "close"}
    with httpx.Client(base_url=base, headers=auth, timeout=10) as http:
        # The initial scan ran once, and every worker reports the same result
        deadline = time.monotonic() + 20
        while (status := http.get("/api/scan").json())["status"] != "idle" or not status["last_scan"]:
            assert time.monotonic() < deadline
            time.sleep(0.2)
        for _ in range(10):
            again = http.get("/api/scan").json()
            assert again["status"] == "idle"
            assert again["last_scan"] == status["last_scan"]
        assert status["last_scan"]["result"]["scanned"] == 1

        # Listings never miss an upload, whichever worker cached the folder.
        # Concurrent requests keep both workers busy, so both answer.
        def names(_=None) -> set[str]:
            return {item["name"] for item in http.get("/files/docs/").json()["items"]}

        assert http.post("/mkdir/docs").status_code in (200, 201)
        with ThreadPoolExecutor(8) as pool:
            for i in range(10):
                list(pool.map(names, range(16)))  # warm both workers' caches
                assert http.put(f"/files/docs/f{i}.txt", content=b"x").status_code in (200, 201)
                for seen in pool.map(names, range(16)):
                    assert f"f{i}.txt" in seen
