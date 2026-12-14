"""
File responses that stop reading the file when the client goes away (issue #27).

Starlette 0.41's ``FileResponse`` never listens for ``http.disconnect``, and
uvicorn (ASGI spec 2.3) silently drops every ``send()`` after the client has
disconnected. Together, an abandoned download keeps reading the rest of the
file, 64 KiB at a time, on the single event loop: a media player that gives up
on a 2 GB video burns a core for minutes and starves every live request.

``DisconnectAwareFileResponse`` watches ``receive()`` for ``http.disconnect``
and makes the next ``send()`` raise, the behaviour ASGI spec 2.4 asks of
servers. Raising (rather than cancelling the response) lets Starlette's own
``async with anyio.open_file(...)`` unwind through a normal exception, so the
file handle is closed straight away: with anyio 4, a cancelled scope skips
``AsyncFile.aclose()`` and the handle would linger until garbage collection.

Always serve files through this class, never through a bare ``FileResponse``.
"""
import logging
import os
from email.utils import formatdate

import anyio
from starlette.responses import FileResponse
from starlette.types import Message, Receive, Scope, Send

logger = logging.getLogger(__name__)


class ClientDisconnected(OSError):
    """Raised by the guarded ``send()`` once the client has disconnected."""


class DisconnectAwareFileResponse(FileResponse):
    """A ``FileResponse`` that stops reading the file as soon as the client disconnects."""

    def _should_use_range(self, http_if_range: str, stat_result: os.stat_result) -> bool:
        # Starlette compares If-Range with the ETag it would have made itself;
        # a caller may have sent its own (S3 sends the MD5).
        return http_if_range in (
            self.headers.get("etag"),
            formatdate(stat_result.st_mtime, usegmt=True),
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await super().__call__(scope, receive, send)
            return

        disconnected = anyio.Event()

        async def watch_disconnect() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass
            disconnected.set()

        async def guarded_send(message: Message) -> None:
            if disconnected.is_set():
                raise ClientDisconnected()
            await send(message)
            # The disconnect may have arrived while send() was blocked on flow
            # control; stop before reading another chunk.
            if disconnected.is_set() and message.get("more_body", False):
                raise ClientDisconnected()

        async with anyio.create_task_group() as task_group:
            task_group.start_soon(watch_disconnect)
            try:
                await super().__call__(scope, receive, guarded_send)
            except ClientDisconnected:
                logger.debug("Client disconnected, stopped sending %s", self.path)
            finally:
                task_group.cancel_scope.cancel()
