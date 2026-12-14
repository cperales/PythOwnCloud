"""ASGI entry point: ``uvicorn entrypoint:app`` serves this app."""

from pythowncloud.infrastructure.fast_api import create_app

app = create_app()
