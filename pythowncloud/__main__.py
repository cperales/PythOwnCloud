"""``python -m pythowncloud``: run the server with POC_WORKERS uvicorn workers."""
import asyncio

import uvicorn

from pythowncloud.config import settings


def main() -> None:
    if settings.workers > 1:
        # Set WAL mode and create the schema before the workers race to do it
        from pythowncloud import db

        asyncio.run(db.prepare())
    uvicorn.run(
        "pythowncloud.infrastructure.fast_api:create_server_app",
        factory=True,
        host=settings.host,
        port=settings.port,
        workers=settings.workers,
    )


if __name__ == "__main__":
    main()
