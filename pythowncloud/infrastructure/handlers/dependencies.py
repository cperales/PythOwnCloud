"""FastAPI dependencies that hand the routers their use cases."""
from fastapi import Request

from pythowncloud.application.services import ListingService


def get_listing(request: Request) -> ListingService:
    return request.app.state.container.listing
