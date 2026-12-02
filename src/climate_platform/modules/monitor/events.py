"""In-process event fan-out for ``GET /api/stream`` (SSE).

The dashboard ``HttpDataSource.subscribe`` consumes default ``message`` events and parses
each ``data:`` line as ``{type: tick|batch|alert|alertUpdate, ...}`` (``monitor-ui/js/api.js``).
Subscribers are ``asyncio.Queue`` objects; publishers may run on the event loop (alerts API)
or a thread, so delivery is scheduled with ``loop.call_soon_threadsafe``.

Cross-process batch events (builder worker -> API) are out of scope for this in-process bus;
the dashboard still reflects new batches by polling ``/api/batches`` / ``/api/status``.
"""

from __future__ import annotations

import asyncio
import threading


class EventBus:
    def __init__(self) -> None:
        self._subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []
        self._lock = threading.Lock()

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=256)
        loop = asyncio.get_running_loop()
        with self._lock:
            self._subscribers.append((loop, queue))
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        with self._lock:
            self._subscribers = [
                (loop, item) for loop, item in self._subscribers if item is not queue
            ]

    def publish(self, event: dict) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for loop, queue in subscribers:
            try:
                loop.call_soon_threadsafe(self._put, queue, event)
            except RuntimeError:  # loop already closed
                continue

    @staticmethod
    def _put(queue: asyncio.Queue, event: dict) -> None:
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            pass


bus = EventBus()


def publish_alert(alert: dict) -> None:
    bus.publish({"type": "alert", "alert": alert})


def publish_alert_update(alert: dict) -> None:
    bus.publish({"type": "alertUpdate", "alert": alert})


def publish_batch(batch: dict) -> None:
    bus.publish({"type": "batch", "batch": batch})
