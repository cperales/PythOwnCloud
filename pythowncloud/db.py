"""
Database — aiosqlite connection and all SQL query functions.
The connection is opened on startup and lives in the Python process.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Collection

import aiosqlite

from pythowncloud.config import settings

logger = logging.getLogger(__name__)

_conn: aiosqlite.Connection | None = None

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS files (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    path        TEXT NOT NULL UNIQUE,
    filename    TEXT NOT NULL,
    extension   TEXT,
    size        INTEGER NOT NULL,
    checksum    TEXT NOT NULL,
    is_dir      INTEGER NOT NULL DEFAULT 0,
    author      TEXT NOT NULL DEFAULT 'admin',
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    modified_at TEXT NOT NULL,
    scanned_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_files_filename  ON files (filename);
CREATE INDEX IF NOT EXISTS idx_files_extension ON files (extension);
CREATE INDEX IF NOT EXISTS idx_files_modified  ON files (modified_at);

CREATE TABLE IF NOT EXISTS sessions (
    token       TEXT PRIMARY KEY,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    expires_at  TEXT NOT NULL
);
"""


# ─── Connection lifecycle ────────────────────────────────────────────────────

async def create_pool() -> None:
    """Open the SQLite connection and enable WAL mode."""
    global _conn
    db_path = settings.db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Several workers may write at once: wait for the lock instead of failing
        _conn = await aiosqlite.connect(str(db_path), timeout=30)
    except sqlite3.OperationalError as e:
        logger.error(f"Failed to connect to DB at {db_path}: {e}")
        raise
    await _conn.execute("PRAGMA busy_timeout=30000")
    # Enable WAL mode for better concurrency
    await _conn.execute("PRAGMA journal_mode=WAL")
    # Set row_factory so rows can be accessed by column name
    _conn.row_factory = aiosqlite.Row
    logger.info(f"DB connection opened at {db_path}")


async def is_empty() -> bool:
    """Return True if the files table has no rows (fresh DB)."""
    if _conn is None:
        return True
    cursor = await _conn.execute("SELECT COUNT(*) FROM files")
    row = await cursor.fetchone()
    return row[0] == 0


async def close_pool() -> None:
    """Close the SQLite connection."""
    global _conn
    if _conn:
        await _conn.close()
        _conn = None
        logger.info("DB connection closed")


def get_pool() -> aiosqlite.Connection | None:
    """Return the SQLite connection (or None if not initialized)."""
    return _conn


async def prepare() -> None:
    """Set WAL mode and create the schema once, before the workers start.

    Workers that start together on a new database would all switch it to WAL
    and create the tables at the same moment, and SQLite can answer "database
    is locked" at once there, without the busy timeout. Once this has run,
    their setup only reads.
    """
    await create_pool()
    try:
        await init_schema()
    finally:
        await close_pool()


async def init_schema() -> None:
    """Create tables and indexes."""
    if _conn is None:
        return
    await _conn.executescript(SCHEMA_SQL)
    await _conn.commit()
    logger.info("DB schema initialised")

    # Migrate: add md5 column if it doesn't exist
    try:
        await _conn.execute("ALTER TABLE files ADD COLUMN md5 TEXT DEFAULT ''")
        await _conn.commit()
        logger.info("Added md5 column to files table")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e):
            raise
        # Column already exists


# ─── File queries ────────────────────────────────────────────────────────────

async def upsert_file(
    *,
    path: str,
    filename: str,
    extension: str | None,
    size: int,
    checksum: str,
    is_dir: bool,
    modified_at: datetime,
    md5: str = "",
) -> None:
    """Upsert a file record. INSERT ... ON CONFLICT DO UPDATE."""
    # "." is the storage root (mkdir or a directory marker naming it): a row for
    # it would be listed as a "./" folder inside itself.
    if _conn is None or path == ".":
        return
    # Convert datetime to ISO 8601 string
    modified_str = modified_at.isoformat()
    await _conn.execute(
        """
        INSERT INTO files (path, filename, extension, size, checksum, is_dir, modified_at, scanned_at, md5)
        VALUES (?, ?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), ?)
        ON CONFLICT (path) DO UPDATE
            SET filename    = excluded.filename,
                extension   = excluded.extension,
                size        = excluded.size,
                checksum    = excluded.checksum,
                is_dir      = excluded.is_dir,
                modified_at = excluded.modified_at,
                scanned_at  = strftime('%Y-%m-%dT%H:%M:%SZ', 'now'),
                md5         = excluded.md5
        """,
        (path, filename, extension, size, checksum, int(is_dir), modified_str, md5),
    )
    await _conn.commit()


async def delete_file_row(path: str) -> None:
    """Delete a file record by path."""
    if _conn is None:
        return
    await _conn.execute("DELETE FROM files WHERE path = ?", (path,))
    await _conn.commit()


async def delete_directory_rows(path: str) -> None:
    """Delete a directory record and all descendants."""
    if _conn is None:
        return
    # Compares with substr, not LIKE, so _ and % in folder names are not wildcards
    # (deleting "a_b" must not delete "axb/...").
    base = path + "/"
    await _conn.execute(
        "DELETE FROM files WHERE path = ? OR substr(path, 1, length(?)) = ?",
        (path, base, base),
    )
    await _conn.commit()


async def copy_rows(source_prefix: str, dest_prefix: str) -> None:
    """Copy every row under source_prefix (not the source row itself) to dest_prefix.

    The copies keep their checksums: copying files does not change their contents.
    """
    if _conn is None:
        return
    base = source_prefix + "/"
    await _conn.execute(
        """
        INSERT INTO files (path, filename, extension, size, checksum, is_dir, author,
                           modified_at, scanned_at, md5)
        SELECT ? || substr(path, length(?) + 1), filename, extension, size, checksum,
               is_dir, author, modified_at, strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), md5
        FROM files
        WHERE substr(path, 1, length(?)) = ?
        ON CONFLICT (path) DO UPDATE
            SET filename    = excluded.filename,
                extension   = excluded.extension,
                size        = excluded.size,
                checksum    = excluded.checksum,
                is_dir      = excluded.is_dir,
                modified_at = excluded.modified_at,
                scanned_at  = excluded.scanned_at,
                md5         = excluded.md5
        """,
        (dest_prefix + "/", base, base, base),
    )
    await _conn.commit()


async def get_file_row(path: str) -> dict[str, Any] | None:
    """Get a single file record by path."""
    if _conn is None:
        return None
    cursor = await _conn.execute("SELECT * FROM files WHERE path = ?", (path,))
    row = await cursor.fetchone()
    return dict(row) if row else None


async def list_directory(parent_path: str) -> list[dict[str, Any]]:
    """Return direct children of parent_path, dirs first then files."""
    if _conn is None:
        return []

    # Root is stored with empty string; sub-paths with no leading slash
    if parent_path in ("", "/"):
        # Top-level: path has no slash
        query = """
            SELECT * FROM files
            WHERE path NOT LIKE '%/%'
              AND path != ''
            ORDER BY is_dir DESC, filename ASC
        """
        cursor = await _conn.execute(query)
    else:
        # Compares with substr, not LIKE, so _ and % in folder names are not wildcards
        base = parent_path.strip("/") + "/"
        query = """
            SELECT * FROM files
            WHERE substr(path, 1, length(?)) = ?
              AND instr(substr(path, length(?) + 1), '/') = 0
            ORDER BY is_dir DESC, filename ASC
        """
        cursor = await _conn.execute(query, (base, base, base))

    rows = [dict(r) for r in await cursor.fetchall()]

    # Files uploaded through S3 (PutObject, multipart, CopyObject) get no is_dir row
    # for their parent folders, so add the folders implied by file paths.
    base = parent_path.strip("/")
    base = f"{base}/" if base else ""
    query = """
        SELECT substr(path, 1, length(?) + instr(substr(path, length(?) + 1), '/') - 1) AS dir,
               MAX(modified_at) AS modified_at
        FROM files
        WHERE substr(path, 1, length(?)) = ?
          AND instr(substr(path, length(?) + 1), '/') > 0
        GROUP BY dir
    """
    cursor = await _conn.execute(query, (base, base, base, base, base))
    known = {r["path"] for r in rows}
    implied = [
        {
            "id": None,
            "path": dir_path,
            "filename": dir_path[len(base):],
            "extension": None,
            "size": 0,
            "checksum": "",
            "is_dir": 1,
            "author": "admin",
            "created_at": modified_at,
            "modified_at": modified_at,
            "scanned_at": modified_at,
            "md5": "",
        }
        for dir_path, modified_at in await cursor.fetchall()
        if dir_path not in known
    ]
    if implied:
        rows.extend(implied)
        rows.sort(key=lambda r: (not r["is_dir"], r["filename"]))
    return rows


async def list_all_under(
    prefix: str,
    after_key: str = "",
    limit: int = 0,
) -> list[dict[str, Any]]:
    """
    Return files (recursively) under a prefix, excluding directories.
    Used for S3 flat listing (no delimiter) with keyset pagination support.

    Args:
        prefix: Directory prefix to search under
        after_key: Keyset cursor — only return files with path > after_key (for pagination)
        limit: If > 0, fetch up to limit+1 rows (the extra row detects truncation)

    Returns only files where is_dir = 0, sorted by path.
    """
    if _conn is None:
        return []

    # Normalize prefix: strip leading/trailing slashes
    prefix = prefix.strip("/")

    conditions = ["is_dir = 0"]
    params: list[Any] = []

    if prefix:
        conditions.append("substr(path, 1, length(?)) = ?")
        params.extend([f"{prefix}/", f"{prefix}/"])

    if after_key:
        conditions.append("path > ?")
        params.append(after_key)

    where = "WHERE " + " AND ".join(conditions)
    query = f"SELECT * FROM files {where} ORDER BY path ASC"

    if limit > 0:
        query += f" LIMIT {limit + 1}"  # fetch one extra to cheaply detect truncation

    cursor = await _conn.execute(query, params)
    rows = await cursor.fetchall()
    return [dict(r) for r in rows]


async def search_files(
    q: str | None = None,
    extension: str | None = None,
    modified_after: datetime | None = None,
    modified_before: datetime | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Search files by name, extension, and date range."""
    if _conn is None:
        return []

    conditions: list[str] = []
    params: list[Any] = []

    if q:
        conditions.append("filename LIKE ?")
        params.append(f"%{q}%")
    if extension:
        conditions.append("extension = ?")
        params.append(extension.lstrip(".").lower())
    if modified_after:
        conditions.append("modified_at >= ?")
        params.append(modified_after.isoformat())
    if modified_before:
        conditions.append("modified_at <= ?")
        params.append(modified_before.isoformat())

    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    params.append(limit)
    query = f"SELECT * FROM files {where} ORDER BY modified_at DESC LIMIT ?"

    cursor = await _conn.execute(query, params)
    rows = await cursor.fetchall()
    return [dict(r) for r in rows]


async def all_paths() -> list[str]:
    """Return the path of every row."""
    if _conn is None:
        return []
    cursor = await _conn.execute("SELECT path FROM files")
    return [row[0] for row in await cursor.fetchall()]


async def delete_paths(paths: Collection[str]) -> int:
    """Delete exactly these rows. Returns count deleted."""
    if _conn is None or not paths:
        return 0
    # executemany: one parameter per statement, so any number of paths fits
    # (an IN list is capped by SQLite), and nothing runs in between.
    cursor = await _conn.executemany(
        "DELETE FROM files WHERE path = ?", [(path,) for path in paths]
    )
    await _conn.commit()
    return cursor.rowcount


async def move_file_row(source_path: str, dest_path: str) -> None:
    """Move a single file record: update path, filename, and extension."""
    if _conn is None:
        return

    dest_filename = Path(dest_path).name
    dest_ext = Path(dest_path).suffix.lstrip(".").lower() if "." in dest_path else ""

    await _conn.execute(
        "UPDATE files SET path = ?, filename = ?, extension = ? WHERE path = ?",
        (dest_path, dest_filename, dest_ext, source_path),
    )
    await _conn.commit()


async def move_directory_rows(source_prefix: str, dest_prefix: str) -> int:
    """Move all rows with source_prefix path to use dest_prefix. Returns count updated."""
    if _conn is None:
        return 0

    # Find the row itself and every row under it. Compares with substr, not LIKE,
    # so _ and % in folder names are not wildcards (moving "a_b" must not touch "axb/").
    base = source_prefix + "/"
    cursor = await _conn.execute(
        "SELECT path FROM files WHERE path = ? OR substr(path, 1, length(?)) = ?",
        (source_prefix, base, base),
    )
    rows = await cursor.fetchall()

    count = 0
    for (old_path,) in rows:
        # Replace the source prefix with the destination prefix
        if old_path == source_prefix:
            new_path = dest_prefix
        else:
            # old_path is like "source/subdir/file.txt"
            # Replace "source" with "dest"
            suffix = old_path[len(source_prefix) + 1:]  # Skip the slash
            new_path = f"{dest_prefix}/{suffix}"

        new_filename = Path(new_path).name
        new_ext = Path(new_path).suffix.lstrip(".").lower() if "." in new_path else ""

        await _conn.execute(
            "UPDATE files SET path = ?, filename = ?, extension = ? WHERE path = ?",
            (new_path, new_filename, new_ext, old_path),
        )
        count += 1

    await _conn.commit()
    return count


async def list_all_directories() -> list[str]:
    """Return all directory paths in the database, sorted."""
    if _conn is None:
        return []

    cursor = await _conn.execute("SELECT path FROM files WHERE is_dir = 1 ORDER BY path")
    rows = await cursor.fetchall()
    return [row[0] for row in rows]


# ─── Session queries ────────────────────────────────────────────────────────

async def create_session(token: str, expires_at: datetime) -> None:
    """Create a new session."""
    if _conn is None:
        return
    expires_str = expires_at.isoformat()
    await _conn.execute(
        "INSERT INTO sessions (token, expires_at) VALUES (?, ?)",
        (token, expires_str),
    )
    await _conn.commit()


async def get_session(token: str) -> dict[str, Any] | None:
    """Return session row only if it exists and has not expired."""
    if _conn is None:
        return None
    cursor = await _conn.execute(
        "SELECT * FROM sessions WHERE token = ? AND expires_at > strftime('%Y-%m-%dT%H:%M:%SZ', 'now')",
        (token,),
    )
    row = await cursor.fetchone()
    return dict(row) if row else None


async def delete_session(token: str) -> None:
    """Delete a session."""
    if _conn is None:
        return
    await _conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
    await _conn.commit()


async def purge_expired_sessions() -> int:
    """Delete all expired sessions. Returns count deleted."""
    if _conn is None:
        return 0
    cursor = await _conn.execute(
        "DELETE FROM sessions WHERE expires_at <= strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
    )
    await _conn.commit()
    return cursor.rowcount
