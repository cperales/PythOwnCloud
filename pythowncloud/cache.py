"""Listing cache access for the routers' mutation paths.

The cache itself is the server container's ListingCache. These helpers stay
until uploads, deletes and moves become services that invalidate it themselves.
"""
from pythowncloud.infrastructure.container import default_container


def invalidate_listing_cache(rel_path: str) -> None:
    """Forget the cached listings a change at rel_path affects (its ancestors and everything under it)."""
    default_container.listing_cache.invalidate(rel_path)


def clear_listing_cache() -> None:
    default_container.listing_cache.clear()
