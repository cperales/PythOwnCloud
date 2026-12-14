"""Thumbnails adapter over ``pythowncloud.thumbnails``: WebP files in the thumbnails dir."""
from __future__ import annotations

import asyncio
import posixpath
from pathlib import Path

import pythowncloud.thumbnails as thumbnails
from pythowncloud.config import settings
from pythowncloud.domain.repositories import ThumbnailResult


def _extension(path: str) -> str:
    return posixpath.splitext(path)[1].lstrip(".").lower()


def _list_thumbnails() -> list[str]:
    root = settings.thumbnails_path
    return [t.relative_to(root).as_posix().removesuffix(".webp") for t in root.rglob("*.webp") if t.is_file()]


class LocalThumbnails:
    def wanted(self, path: str, size: int) -> bool:
        return (
            thumbnails.is_thumbable(_extension(path))
            and not thumbnails.thumbnail_exists(path)
            and 0 < size <= settings.thumb_max_source_bytes
        )

    async def generate(self, path: str) -> ThumbnailResult:
        return await thumbnails.generate_thumbnail(
            Path(settings.storage_path) / path, thumbnails.thumb_path_for(path), _extension(path)
        )

    async def paths(self) -> list[str]:
        return await asyncio.to_thread(_list_thumbnails)

    def remove(self, path: str) -> None:
        thumbnails.invalidate_thumbnail(path)
