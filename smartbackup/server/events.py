"""Progress events: published from worker threads, streamed to the UI as Server-Sent Events."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import AsyncIterator, List, Optional, Tuple

Subscription = Tuple[asyncio.AbstractEventLoop, "asyncio.Queue[dict]"]


def _offer(q: "asyncio.Queue[dict]", event: dict) -> None:
    if q.full():  # a slow client loses old progress, never the newest
        try:
            q.get_nowait()
        except asyncio.QueueEmpty:
            pass
    q.put_nowait(event)


class EventBus:
    """Thread-safe fan-out of event dicts to asyncio subscribers."""

    def __init__(self, queue_size: int = 500):
        self._lock = threading.Lock()
        self._subs: List[Subscription] = []
        self._queue_size = queue_size
        self.seq = 0
        self.last: Optional[dict] = None

    def publish(self, event: dict) -> None:
        with self._lock:
            self.seq += 1
            ev = {"seq": self.seq, "time": round(time.time(), 3), **event}
            self.last = ev
            subs = list(self._subs)
        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(_offer, q, ev)
            except RuntimeError:
                pass  # that client's loop is closed

    def subscribe(self) -> Subscription:
        """Call from inside the running event loop."""
        sub = (asyncio.get_running_loop(), asyncio.Queue(maxsize=self._queue_size))
        with self._lock:
            self._subs.append(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        with self._lock:
            if sub in self._subs:
                self._subs.remove(sub)

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subs)


def format_sse(event: dict) -> str:
    return f"id: {event.get('seq', 0)}\ndata: {json.dumps(event, default=str)}\n\n"


async def sse_stream(bus: EventBus, is_disconnected, heartbeat: float = 15.0) -> AsyncIterator[str]:
    """Yield SSE frames: the latest event first (so a new page shows current progress), then live ones."""
    sub = bus.subscribe()
    try:
        yield "retry: 2000\n\n"
        if bus.last is not None:
            yield format_sse(bus.last)
        while True:
            if await is_disconnected():
                break
            try:
                ev = await asyncio.wait_for(sub[1].get(), timeout=heartbeat)
            except asyncio.TimeoutError:
                yield ": keep-alive\n\n"
                continue
            yield format_sse(ev)
    finally:
        bus.unsubscribe(sub)
