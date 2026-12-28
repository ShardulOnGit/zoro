"""In-process pub/sub event bus for streaming task progress over WebSocket."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from .models import utc_now


@dataclass(frozen=True)
class Event:
    session_id: str
    seq: int
    ts: str
    type: str
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "seq": self.seq,
            "ts": self.ts,
            "type": self.type,
            "data": self.data,
        }


TERMINAL_EVENT_TYPES: frozenset[str] = frozenset(
    {"task.completed", "task.failed", "task.cancelled", "task.unverified"}
)


class EventBus:
    """Per-session ordered event log with live fan-out to WebSocket subscribers.

    The bus is single-threaded: ``publish`` is synchronous and must be called from the event
    loop. Each subscriber gets a bounded queue; if a client is too slow the oldest queued
    event is dropped (the full history stays available for replay via ``?after=<seq>``).
    """

    def __init__(
        self, *, history_limit: int = 4000, subscriber_limit: int = 1024
    ) -> None:
        self._history_limit = history_limit
        self._subscriber_limit = subscriber_limit
        self._seq: dict[str, int] = {}
        self._history: dict[str, deque[Event]] = {}
        self._subscribers: dict[str, set[asyncio.Queue[Event]]] = {}

    def publish(
        self, session_id: str, event_type: str, data: dict[str, Any] | None = None
    ) -> Event:
        seq = self._seq.get(session_id, 0) + 1
        self._seq[session_id] = seq
        event = Event(
            session_id=session_id,
            seq=seq,
            ts=utc_now(),
            type=event_type,
            data=data or {},
        )
        hist = self._history.get(session_id)
        if hist is None:
            hist = deque(maxlen=self._history_limit)
            self._history[session_id] = hist
        hist.append(event)
        for queue in list(self._subscribers.get(session_id, ())):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(event)
        return event

    def history(self, session_id: str) -> list[Event]:
        return list(self._history.get(session_id, ()))

    def last_seq(self, session_id: str) -> int:
        return self._seq.get(session_id, 0)

    def subscribe(self, session_id: str) -> asyncio.Queue[Event]:
        queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=self._subscriber_limit)
        self._subscribers.setdefault(session_id, set()).add(queue)
        return queue

    def unsubscribe(self, session_id: str, queue: asyncio.Queue[Event]) -> None:
        subs = self._subscribers.get(session_id)
        if subs is not None:
            subs.discard(queue)
            if not subs:
                self._subscribers.pop(session_id, None)
