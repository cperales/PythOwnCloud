"""FileIndex adapter over the SQLite ``files`` table (``pythowncloud.db``)."""
from __future__ import annotations

from dataclasses import fields
from datetime import datetime, timezone
from typing import Any, Collection

import pythowncloud.db as db
from pythowncloud.domain.entities import Entry, Folder, FolderListing, IndexRecord, StoredFile


def parse_timestamp(value: str | datetime) -> datetime:
    """A stored ISO 8601 timestamp as an aware datetime (UTC when it carries no zone)."""
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def row_to_entry(row: dict[str, Any]) -> Entry:
    """A ``files`` row (or a folder implied by one) as an entity."""
    modified_at = parse_timestamp(row["modified_at"])
    if row["is_dir"]:
        return Folder(path=row["path"], name=row["filename"], modified_at=modified_at)
    return StoredFile(
        path=row["path"],
        name=row["filename"],
        size=row["size"],
        modified_at=modified_at,
        checksum=row.get("checksum") or "",
        md5=row.get("md5") or "",
        extension=row.get("extension"),
    )


class SqliteFileIndex:
    """Reads the index through the module-level connection in ``pythowncloud.db``.

    While that connection is closed (no lifespan ran), queries return nothing.
    """

    @property
    def available(self) -> bool:
        return db.get_pool() is not None

    async def get(self, path: str) -> Entry | None:
        row = await db.get_file_row(path)
        return row_to_entry(row) if row else None

    async def list_children(self, folder: str) -> FolderListing:
        # db.list_directory adds the folders implied by deeper file paths.
        folders: list[Folder] = []
        files: list[StoredFile] = []
        for row in await db.list_directory(folder):
            entry = row_to_entry(row)
            (folders if entry.is_dir else files).append(entry)
        return FolderListing(path=folder, folders=tuple(folders), files=tuple(files))

    async def list_files_under(
        self, prefix: str, after_key: str = "", limit: int = 0
    ) -> list[StoredFile]:
        rows = await db.list_all_under(prefix, after_key=after_key, limit=limit)
        if limit > 0:
            rows = rows[:limit]  # db.list_all_under fetches one extra row
        return [row_to_entry(row) for row in rows]

    async def search(
        self,
        q: str | None = None,
        extension: str | None = None,
        modified_after: datetime | None = None,
        modified_before: datetime | None = None,
        limit: int = 100,
    ) -> list[IndexRecord]:
        rows = await db.search_files(q, extension, modified_after, modified_before, limit)
        return [IndexRecord(**{f.name: row[f.name] for f in fields(IndexRecord)}) for row in rows]

    async def paths(self) -> list[str]:
        return await db.all_paths()

    async def is_empty(self) -> bool:
        return await db.is_empty()

    async def upsert(self, entry: Entry) -> None:
        if entry.is_dir:
            await db.upsert_file(
                path=entry.path, filename=entry.name, extension=None, size=0,
                checksum="", is_dir=True, modified_at=entry.modified_at,
            )
        else:
            await db.upsert_file(
                path=entry.path, filename=entry.name, extension=entry.extension,
                size=entry.size, checksum=entry.checksum, is_dir=False,
                modified_at=entry.modified_at, md5=entry.md5,
            )

    async def delete(self, path: str) -> None:
        # The row itself and every row under it
        await db.delete_directory_rows(path)

    async def remove(self, paths: Collection[str]) -> int:
        return await db.delete_paths(paths)

    async def move(self, source: str, dest: str) -> None:
        # The row itself and every row under it
        await db.move_directory_rows(source, dest)

    async def copy(self, source: str, dest: str) -> None:
        await db.copy_rows(source, dest)
