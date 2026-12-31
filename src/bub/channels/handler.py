from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from loguru import logger

from bub.channels.message import ChannelMessage


@dataclass(eq=False, slots=True)
class MessageBatch:
    """A one-shot notification. Clearing a batch also invalidates an outstanding delivery."""

    owner: BufferedMessageHandler
    timer: asyncio.TimerHandle | None = None

    @property
    def live(self) -> bool:
        return self in self.owner._ready

    def release(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
        self.owner._ready.pop(self, None)

    def take(self) -> ChannelMessage | None:
        message = self.owner._ready.get(self)
        if message is not None:
            # Keep the position in receipt order until the turn finishes.
            self.owner._ready[self] = None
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
    ) -> None:
        self._notify = notify
        self._ready: dict[MessageBatch, ChannelMessage | None] = {}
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

    def _record(self, message: ChannelMessage) -> MessageBatch:
        batch = MessageBatch(self)
        self._ready[batch] = message
        return batch

    def _seal(self) -> MessageBatch | None:
        if not self._pending_messages:
            return None
        batch = self._record(ChannelMessage.from_batch(self._pending_messages))
        self._pending_messages.clear()
        return batch

    def clear(self, before: MessageBatch | None = None) -> None:
        """A command seals its predecessors, so the open buffer always belongs to later arrivals."""
        if before not in self._ready:
            before = None
        for batch in list(self._ready):
            if batch is before:
                break
            batch.release()
        if before is None:
            self._pending_messages.clear()
            self._stop_timer()
        if not self._pending_messages and not self._ready.keys() - {before}:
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
        self._notify(self._record(message))

    async def __call__(self, message: ChannelMessage) -> None:
        now = self._loop.time()
        if message.kind == "command":
            # Record receipt order, but deliver the command first.
            deadline = self._timer.when() if self._timer else now
            previous = self._seal()
            self._stop_timer()
            self.deliver(message)
            if previous is not None:
                # A command must not accelerate work waiting for its debounce deadline.
                previous.timer = self._loop.call_at(deadline, self._notify, previous)
            return
        if not message.is_active and (
            self._last_active_time is None or now - self._last_active_time > self.active_time_window
        ):
            self._last_active_time = None
            logger.info(
                "session.message received ignored session_id={}, content={}", message.session_id, message.content
            )
            return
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
