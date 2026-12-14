"""The SessionStore contract, checked against both adapters: in-memory and SQLite."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import pythowncloud.db as db
from pythowncloud.config import settings
from pythowncloud.infrastructure.repositories.memory import InMemorySessionStore
from pythowncloud.infrastructure.repositories.sqlite_sessions import SqliteSessionStore

NOW = datetime.now(timezone.utc)
PAST = NOW - timedelta(hours=1)
FUTURE = NOW + timedelta(hours=1)


async def _memory(tmp_path=None):
    return InMemorySessionStore()


async def _sqlite(tmp_path):
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "db_path_dir", str(tmp_path))
        await db.create_pool()
    await db.init_schema()
    return SqliteSessionStore()


@pytest.fixture(params=["memory", "sqlite"])
def check(request, tmp_path):
    make = {"memory": _memory, "sqlite": _sqlite}[request.param]

    def run(fn):
        async def go():
            store = await make(tmp_path)
            try:
                return await fn(store)
            finally:
                await db.close_pool()
        return asyncio.run(go())
    return run


def test_exists_and_unknown_token(check):
    async def go(store):
        await store.create("known", FUTURE)
        return await store.valid("known"), await store.valid("unknown")
    assert check(go) == (True, False)


def test_expired_token_is_not_valid(check):
    async def go(store):
        await store.create("old", PAST)
        return await store.valid("old")
    assert check(go) is False


def test_delete(check):
    async def go(store):
        await store.create("gone", FUTURE)
        await store.delete("gone")
        await store.delete("missing")
        return await store.valid("gone")
    assert check(go) is False


def test_purge_expired_keeps_live_sessions(check):
    async def go(store):
        await store.create("old1", PAST)
        await store.create("old2", PAST)
        await store.create("live", FUTURE)
        purged = await store.purge_expired()
        return purged, await store.valid("live"), await store.valid("old1")
    assert check(go) == (2, True, False)


def test_sqlite_store_is_unavailable_while_closed(tmp_path):
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "db_path_dir", str(tmp_path))
        store = SqliteSessionStore()
        assert store.available is False
    assert asyncio.run(store.valid("anything")) is False
