from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from itertools import count
from weakref import WeakSet

from bub.channels.message import ChannelMessage


@dataclass(eq=False, slots=True, weakref_slot=True)
class MessageBatch:
    """A batch keeps its original deadline when a command starts a new batch."""

    owner: BufferedMessageHandler
    order: int
    message: ChannelMessage | None = None
    pending: list[ChannelMessage] = field(default_factory=list)
    timer: asyncio.TimerHandle | None = None

    @property
    def live(self) -> bool:
        return self in self.owner._batches

    def release(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
        self.pending.clear()
        self.message = None
        self.owner._batches.discard(self)

    def take(self) -> ChannelMessage | None:
        message, self.message = self.message, None
        return message


class BufferedMessageHandler:
    """Collect messages until their debounce deadline, keeping commands separate."""

    def __init__(
        self,
        notify: Callable[[MessageBatch], None],
        *,
        active_time_window: float,
        max_wait_seconds: float,
        debounce_seconds: float,
        order: Iterator[int] | None = None,
    ) -> None:
        self._notify = notify
        self._order = order if order is not None else count()
        # The timer, queue or running turn owns the batch. Tracking it for quit must not extend its lifetime.
        self._batches: WeakSet[MessageBatch] = WeakSet()
        self._open: MessageBatch | None = None
        self._last_active_time: float | None = None
        self._loop = asyncio.get_running_loop()
        self.active_time_window = active_time_window
        self.max_wait_seconds = max_wait_seconds
        self.debounce_seconds = debounce_seconds

    def _record(self, message: ChannelMessage | None = None) -> MessageBatch:
        batch = MessageBatch(self, next(self._order), message)
        self._batches.add(batch)
        return batch

    def clear(self, before: MessageBatch | None = None) -> None:
        for batch in list(self._batches):
            if before is None or batch.order < before.order:
                batch.release()
        if self._open is not None and not self._open.live:
            self._open = None
        if not any(batch is not before for batch in self._batches):
            self._last_active_time = None

    def split(self) -> None:
        self._open = None

    def deliver(self, message: ChannelMessage) -> None:
        self._notify(self._record(message))

    def _flush(self, batch: MessageBatch) -> None:
        batch.timer = None
        batch.message = ChannelMessage.from_batch(batch.pending)
        batch.pending.clear()
        if self._open is batch:
            self._open = None
        self._notify(batch)

    async def __call__(self, message: ChannelMessage) -> None:
        if message.kind == "command":
            self.split()
            self.deliver(message)
            return

        now = self._loop.time()
        if message.is_active:
            self._last_active_time = now
        elif self._last_active_time is None or now - self._last_active_time > self.active_time_window:
            return

        if self._open is None:
            self._open = self._record()
        batch = self._open
        batch.pending.append(message)
        if batch.timer is not None and not batch.timer.cancelled():
            if not message.is_active:
                return
            batch.timer.cancel()
        delay = self.debounce_seconds if message.is_active else self.max_wait_seconds
        batch.timer = self._loop.call_later(delay, self._flush, batch)
