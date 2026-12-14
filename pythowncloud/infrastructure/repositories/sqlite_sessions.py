"""SessionStore adapter over the SQLite ``sessions`` table (``pythowncloud.db``)."""
from __future__ import annotations

from datetime import datetime

import pythowncloud.db as db


class SqliteSessionStore:
    """Sessions stored through the module-level connection in ``pythowncloud.db``."""

    @property
    def available(self) -> bool:
        return db.get_pool() is not None

    async def create(self, token: str, expires_at: datetime) -> None:
        await db.create_session(token, expires_at)

    async def valid(self, token: str) -> bool:
        return await db.get_session(token) is not None

    async def delete(self, token: str) -> None:
        await db.delete_session(token)

    async def purge_expired(self) -> int:
        return await db.purge_expired_sessions()
