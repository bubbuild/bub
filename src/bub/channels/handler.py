from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from itertools import count

from loguru import logger

from bub.channels.message import ChannelMessage


@dataclass(eq=False, slots=True)
class MessageBatch:
    """A one-shot notification. Clearing a batch also invalidates an outstanding delivery."""

    owner: BufferedMessageHandler
    message: ChannelMessage | None
    order: int
    timer: asyncio.TimerHandle | None = None

    @property
    def live(self) -> bool:
        return self in self.owner._ready

    def release(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
        self.message = None
        self.owner._ready.discard(self)

    def take(self) -> ChannelMessage | None:
        message, self.message = self.message, None
        return message


class BufferedMessageHandler:
    """A message handler that buffers incoming messages and processes them in batch with debounce and active time window."""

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
        self._ready: set[MessageBatch] = set()
        self._pending_order: int | None = None
        self._pending_messages: list[ChannelMessage] = []
        self._last_active_time: float | None = None
        self._event = asyncio.Event()
        self._timer: asyncio.TimerHandle | None = None
        self._in_processing: asyncio.Task | None = None
        self._loop = asyncio.get_running_loop()

        self.active_time_window = active_time_window
        self.max_wait_seconds = max_wait_seconds
        self.debounce_seconds = debounce_seconds

    def _reset_timer(self, timeout: float) -> None:
        self._event.clear()
        if self._timer:
            self._timer.cancel()
        self._timer = self._loop.call_later(timeout, self._event.set)

    def _clear_processing(self, task: asyncio.Task | None = None) -> None:
        if task is None or self._in_processing is task:
            self._in_processing = None

    def _ensure_processing(self) -> None:
        if self._in_processing is None or self._in_processing.done():
            task = asyncio.create_task(self._process())
            task.add_done_callback(self._clear_processing)
            self._in_processing = task

    def _record(self, message: ChannelMessage, order: int) -> MessageBatch:
        batch = MessageBatch(self, message, order)
        self._ready.add(batch)
        return batch

    def _seal(self) -> MessageBatch | None:
        if self._pending_order is None:
            return None
        batch = self._record(ChannelMessage.from_batch(self._pending_messages), self._pending_order)
        self._pending_messages.clear()
        self._pending_order = None
        return batch

    def clear(self, before: MessageBatch | None = None) -> None:
        """Drop only work received before the command, even across raw session IDs."""
        for batch in self._ready.copy():
            if before is None or batch.order < before.order:
                batch.release()
        if before is None or (self._pending_order is not None and self._pending_order < before.order):
            self._pending_messages.clear()
            self._pending_order = None
            self._stop_timer()
        if not self._pending_messages and not self._ready - {before}:
            self._last_active_time = None

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._in_processing is not None:
            self._in_processing.cancel()
            self._in_processing = None

    async def _process(self) -> None:
        current = asyncio.current_task()
        try:
            await self._event.wait()
            if batch := self._seal():
                self._notify(batch)
        finally:
            self._clear_processing(current)

    def deliver(self, message: ChannelMessage) -> None:
        self._notify(self._record(message, next(self._order)))

    def split(self) -> None:
        """Separate messages around a command without accelerating the previous deadline."""
        if previous := self._seal():
            deadline = self._timer.when() if self._timer else self._loop.time()
            self._stop_timer()
            previous.timer = self._loop.call_at(deadline, self._notify, previous)

    async def __call__(self, message: ChannelMessage) -> None:
        now = self._loop.time()
        if message.kind == "command":
            self.split()
            self.deliver(message)
            return
        if not message.is_active and (
            self._last_active_time is None or now - self._last_active_time > self.active_time_window
        ):
            self._last_active_time = None
            logger.info(
                "session.message received ignored session_id={}, content={}", message.session_id, message.content
            )
            return
        if self._pending_order is None:
            self._pending_order = next(self._order)
        self._pending_messages.append(message)
        if message.is_active:
            self._last_active_time = now
            logger.info(
                "session.message received active session_id={}, content={}", message.session_id, message.content
            )
            self._reset_timer(self.debounce_seconds)
            self._ensure_processing()
        elif self._last_active_time is not None and (self._in_processing is None or self._in_processing.done()):
            logger.info("session.receive followup session_id={} message={}", message.session_id, message.content)
            self._reset_timer(self.max_wait_seconds)
            self._ensure_processing()
