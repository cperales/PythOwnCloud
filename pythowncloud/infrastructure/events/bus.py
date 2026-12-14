"""In-process event bus: subscribers run in order, inside the request that published."""
from __future__ import annotations

import logging
from typing import Awaitable, Callable

from pythowncloud.domain.events import Event

logger = logging.getLogger(__name__)

Subscriber = Callable[[Event], Awaitable[None]]


class InProcessEventBus:
    def __init__(self) -> None:
        self._subscribers: list[Subscriber] = []

    def subscribe(self, subscriber: Subscriber) -> None:
        self._subscribers.append(subscriber)

    async def publish(self, event: Event) -> None:
        # A failing subscriber (say, a thumbnail on a full disk) must not fail
        # a change that is already on disk and in the index.
        for subscriber in self._subscribers:
            try:
                await subscriber(event)
            except Exception:
                logger.warning("Event subscriber failed for %r", event, exc_info=True)
