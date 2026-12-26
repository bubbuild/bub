import asyncio
from collections.abc import Awaitable, Callable

from loguru import logger

from bub.channels.contracts import MessageHandler
from bub.channels.message import ChannelMessage


class BufferedMessageHandler:
    """A message handler that buffers incoming messages and processes them in batch with debounce and active time window."""

    def __init__(
        self,
        handler: MessageHandler,
        *,
        active_time_window: float,
        max_wait_seconds: float,
        debounce_seconds: float,
        on_batch: Callable[[ChannelMessage, asyncio.Event], Awaitable[None]] | None = None,
    ) -> None:
        self._handler = handler
        self._on_batch = on_batch
        self._pending_messages: list[ChannelMessage] = []
        self._last_active_time: float | None = None
        self._event = asyncio.Event()
        self._timer: asyncio.TimerHandle | None = None
        self._in_processing: asyncio.Task | None = None
        self._loop = asyncio.get_running_loop()

        self.resolved_session_id: str | None = None
        self._discarded = asyncio.Event()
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

    def discard_pending(self) -> None:
        """Drop the batch on explicit stop. Ordinary task cancellation keeps it for retry."""
        # Already flushed batches can be behind a command in the manager's queue.
        self._discarded.set()
        self._discarded = asyncio.Event()
        self._pending_messages.clear()
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._in_processing is not None:
            self._in_processing.cancel()
            # A new message can arrive before the cancelled task's callback runs.
            self._in_processing = None

    async def _process(self) -> None:
        current = asyncio.current_task()
        try:
            await self._event.wait()
            if not self._pending_messages:
                return
            message = ChannelMessage.from_batch(self._pending_messages)
            self._pending_messages.clear()
        finally:
            self._clear_processing(current)
        if self._on_batch is None:
            await self._handler(message)
        else:
            await self._on_batch(message, self._discarded)

    async def __call__(self, message: ChannelMessage) -> None:
        now = self._loop.time()
        if message.kind == "command":
            logger.info(
                "session.message received command session_id={}, content={}", message.session_id, message.content
            )
            await self._handler(message)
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
