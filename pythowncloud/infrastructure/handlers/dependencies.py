"""FastAPI dependencies that hand the routers their use cases."""
from fastapi import Request

from pythowncloud.application.services import (
    ListingService,
    MultipartService,
    StorageService,
    UploadService,
)
from pythowncloud.domain.repositories import FileIndex


def get_index(request: Request) -> FileIndex:
    return request.app.state.container.index


def get_listing(request: Request) -> ListingService:
    return request.app.state.container.listing


def get_storage_service(request: Request) -> StorageService:
    return request.app.state.container.storage


def get_upload_service(request: Request) -> UploadService:
    return request.app.state.container.uploads


def get_multipart_service(request: Request) -> MultipartService:
    return request.app.state.container.multipart
