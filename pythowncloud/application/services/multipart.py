"""S3-style multipart uploads: parts arrive one by one, then become one file."""
from __future__ import annotations

from pythowncloud.application.services.uploads import UploadService
from pythowncloud.domain.entities import StoredFile
from pythowncloud.domain.exceptions import InvalidUploadPart, NoSuchUpload
from pythowncloud.domain.repositories import MultipartStore, StagedFile, UploadedPart


class MultipartService:
    def __init__(self, store: MultipartStore, uploads: UploadService) -> None:
        self.store = store
        self.uploads = uploads

    async def initiate(self, key: str) -> str:
        return await self.store.create(key)

    async def parts(self, upload_id: str) -> dict[int, UploadedPart]:
        """The parts received so far. Raises NoSuchUpload."""
        parts = await self.store.parts(upload_id)
        if parts is None:
            raise NoSuchUpload(upload_id)
        return parts

    async def save_part(self, upload_id: str, number: int, staged: StagedFile) -> None:
        """Keep a received (and verified) part. Raises NoSuchUpload."""
        await self.store.save_part(upload_id, number, staged)

    async def complete(self, upload_id: str, key: str, claimed: dict[int, str]) -> StoredFile:
        """Join the claimed parts (number -> ETag) into the file at key.

        The stored MD5 is "md5-of-the-file"-"number of parts". Raises
        NoSuchUpload, InvalidUploadPart, and the UploadService.store errors.
        The upload is kept when this fails, so it can be retried.
        """
        parts = await self.parts(upload_id)
        if not claimed:
            raise InvalidUploadPart(key, "empty")
        for number, etag in claimed.items():
            if number not in parts:
                raise InvalidUploadPart(key, "missing", number)
            if parts[number].md5 != etag.strip('"'):
                raise InvalidUploadPart(key, "etag", number)

        numbers = sorted(claimed)
        for number in numbers:
            actual = await self.store.part_size(upload_id, number)
            if actual is None:
                raise InvalidUploadPart(key, "file_missing", number)
            if actual != parts[number].size:
                raise InvalidUploadPart(key, "size", number, parts[number].size, actual)

        # Refuse a bad target before spending the time to join the parts
        await self.uploads.check_target(key)
        expected = sum(parts[number].size for number in numbers)
        async with self.store.assemble(upload_id, numbers) as staged:
            if staged.size != expected:
                raise InvalidUploadPart(key, "assembled", 0, expected, staged.size)
            entry = await self.uploads.store(staged, key, md5=f"{staged.md5}-{len(numbers)}")
        await self.store.discard(upload_id)
        return entry

    async def abort(self, upload_id: str) -> None:
        """Drop the upload and its parts; no error when there is none."""
        await self.store.discard(upload_id)
