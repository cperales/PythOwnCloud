"""FastAPI dependencies that hand the routers their use cases."""
from fastapi import Request

from pythowncloud.application.services import ListingService, StorageService


def get_listing(request: Request) -> ListingService:
    return request.app.state.container.listing


def get_storage_service(request: Request) -> StorageService:
    return request.app.state.container.storage
