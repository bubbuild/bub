import asyncio
import contextlib
import contextvars
import functools
from collections.abc import AsyncIterable, Collection, Iterable
from itertools import count

from loguru import logger
from pydantic import Field
from pydantic_settings import SettingsConfigDict

from bub import config
from bub.application import Outcome, WorkChanged
from bub.channels.admission import AdmitDecision, SessionTurnController, TurnSnapshot
from bub.channels.base import Channel, Interface, Lifecycle
from bub.channels.handler import BufferedMessageHandler, MessageBatch
from bub.channels.message import ChannelMessage
from bub.configure import Settings, ensure_config
from bub.envelope import Envelope, content_of, field_of
from bub.framework import BubFramework
from bub.hooks import hookimpl
from bub.streaming import StreamEvent
from bub.turn import TurnState
from bub.utils import wait_until_stopped


@config()
class ChannelSettings(Settings):
    model_config = SettingsConfigDict(env_prefix="BUB_", extra="ignore", env_file=".env")

    enabled_channels: str = Field(
        default="all", description="Comma-separated list of enabled channels, or 'all' for all channels."
    )
    debounce_seconds: float = Field(
        default=1.0,
        description="Minimum seconds between processing two messages from the same channel to prevent overload.",
    )
    max_wait_seconds: float = Field(
        default=10.0,
        description="Maximum seconds to wait for processing before new messages reach the channel.",
    )
    active_time_window: float = Field(
        default=60.0,
        description="Time window in seconds to consider a channel active for processing messages.",
    )
    stream_output: bool = Field(default=False, description="Whether to stream model output to channels in real-time.")


CHANNEL_SYSTEM_PROMPT = """\
<response_instruct>
Before ending this run, you MUST determine whether a response needs to be sent via channel, checking the following conditions:
1. Has the user asked you a question waiting for your answer?
2. Is there any error or important information that needs to be sent to the user immediately?
3. If it is a casual chat, does the conversation need to be continued?

**IMPORTANT:** Your plain/direct reply in this chat will be ignored.
**Therefore, you MUST send messages via channel using the correct skill if a response is needed.**

When responding to a channel message, you MUST:
1. Identify the channel from the message metadata (e.g., `$telegram`, `$discord`)
2. Send your message as instructed by the channel skill (e.g., `telegram` skill for `$telegram` channel)
</response_instruct>"""
"""How the channel manager tells the model to deliver replies for the turns it runs."""

CHANNEL_SYSTEM_PROMPT_PLUGIN = "channel-manager.system-prompt"

# A tool call runs as a child task of ToolExecutor.execute_many's own asyncio.gather(),
# so asyncio.current_task() inside one is not the _run_message task quit() needs to
# spare. This contextvar, set once per turn, survives that gather boundary.
_owning_task: contextvars.ContextVar[asyncio.Task | None] = contextvars.ContextVar(
    "bub_channel_manager_owning_task", default=None
)


class _ChannelSystemPrompt:
    """Add the channel manager's reply instruction to the turns a channel manager runs."""

    def __init__(self, prompt: str) -> None:
        self.prompt = prompt

    @hookimpl
    def system_prompt(self, prompt: str | list[dict], state: TurnState) -> str | None:
        # Turns driven elsewhere (bub acp, SDK hosts calling process_inbound) deliver the output directly.
        if _owning_task.get() is None:
            return None
        return self.prompt


class ChannelManager:
    def __init__(
        self,
        framework: BubFramework,
        enabled_channels: Collection[str] | None = None,
        stream_output: bool | None = None,
        system_prompt: str | None = CHANNEL_SYSTEM_PROMPT,
    ) -> None:
        self.framework = framework
        plugin_manager = framework.plugin_manager
        if system_prompt and not plugin_manager.has_plugin(CHANNEL_SYSTEM_PROMPT_PLUGIN):
            plugin_manager.register(_ChannelSystemPrompt(system_prompt), name=CHANNEL_SYSTEM_PROMPT_PLUGIN)
        self._channels: dict[str, Channel] = self.framework.get_channels(self.on_receive)
        self._settings = ensure_config(ChannelSettings)
        self._stream_output = stream_output if stream_output is not None else self._settings.stream_output
        if enabled_channels is not None:
            self._enabled_channels = list(enabled_channels)
        else:
            self._enabled_channels = self._settings.enabled_channels.split(",")
        self._messages = asyncio.Queue[MessageBatch]()
        self._batch_order = count()
        self._admitting = False
        self._work_publication: asyncio.Task[WorkChanged] | None = None
        self._started_channels: list[Channel] | None = None
        self._session_controllers: dict[str, SessionTurnController] = {}
        self._session_handlers: dict[str, BufferedMessageHandler] = {}
        self._resolved_sessions: dict[str, str] = {}
        self._running: dict[asyncio.Task, MessageBatch] = {}
        self._pending: dict[int, MessageBatch] = {}

    async def on_receive(self, message: ChannelMessage) -> None:
        channel = message.channel
        session_id = message.session_id
        if channel not in self._channels:
            logger.warning(f"Received message from unknown channel '{channel}', ignoring.")
            return
        if session_id not in self._session_handlers:
            self._session_handlers[session_id] = BufferedMessageHandler(
                self._enqueue,
                active_time_window=self._settings.active_time_window,
                max_wait_seconds=self._settings.max_wait_seconds,
                debounce_seconds=self._settings.debounce_seconds,
                order=self._batch_order,
            )
        handler = self._session_handlers[session_id]
        if message.kind == "command":
            resolved = self._resolved_sessions.get(session_id, session_id)
            for sibling in self._handlers_for(resolved):
                sibling.split()
            handler.deliver(message)
        elif self._channels[channel].needs_debounce:
            await handler(message)
        else:
            handler.deliver(message)

    def _enqueue(self, batch: MessageBatch) -> None:
        self._messages.put_nowait(batch)
        self._admitting = True
        self._notify_work()

    def _notify_work(self, completed: Outcome | None = None) -> None:
        if self._started_channels is None:
            return
        busy = self._admitting or any(controller.active_tasks for controller in self._session_controllers.values())
        event = WorkChanged(busy, completed)
        previous = self._work_publication

        async def publish() -> WorkChanged:
            # Preserve snapshot order even when a subscriber awaits.
            if previous is not None:
                await previous
            return await self.framework.events.emit(event)

        self._work_publication = asyncio.create_task(publish())

    def get_channel(self, name: str) -> Channel | None:
        return self._channels.get(name)

    async def dispatch_output(self, message: Envelope) -> bool:
        channel_name = field_of(message, "output_channel", field_of(message, "channel"))
        if channel_name is None:
            return False

        channel_key = str(channel_name)
        channel = self.get_channel(channel_key)
        if channel is None:
            return False

        outbound = ChannelMessage(
            session_id=str(field_of(message, "session_id", f"{channel_key}:default")),
            channel=channel_key,
            chat_id=str(field_of(message, "chat_id", "default")),
            content=content_of(message),
            context=field_of(message, "context", {}),
            kind=field_of(message, "kind", "normal"),
        )
        await channel.send(outbound)
        return True

    def wrap_stream(self, message: Envelope, stream: AsyncIterable[StreamEvent]) -> AsyncIterable[StreamEvent]:
        channel_name = field_of(message, "output_channel", field_of(message, "channel"))
        if channel_name is None:
            return stream

        channel_key = str(channel_name)
        channel = self.get_channel(channel_key)
        if channel is None:
            return stream

        return channel.stream_events(message, stream)

    def _handlers_for(self, session_id: str) -> Iterable[BufferedMessageHandler]:
        for raw_id, handler in self._session_handlers.items():
            if self._resolved_sessions.get(raw_id, raw_id) == session_id:
                yield handler

    async def quit(self, session_id: str) -> None:
        current_task = _owning_task.get() or asyncio.current_task()
        # The invoking command may have awaited other cleanup while newer turns started.
        boundary = self._running.get(current_task) if current_task else None
        for handler in self._handlers_for(session_id):
            handler.clear(boundary)
        controller = self._session_controllers.get(session_id)
        if controller is None:
            return
        for _ in range(len(controller.pending_queue)):
            message = controller.pending_queue.popleft()
            batch = self._pending.get(id(message))
            if batch is not None and batch.live:
                controller.add_pending(message)
            else:
                self._pending.pop(id(message), None)
        tasks = {task for task in controller.active_tasks if task not in self._running or not self._running[task].live}
        cancelled_count = 0
        for task in tasks:
            if task is current_task:
                continue
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            cancelled_count += 1
        controller.active_tasks.difference_update(task for task in tasks if task is not current_task)
        self._drop_empty_controller(session_id)
        logger.info(f"channel.manager quit session_id={session_id}, cancelled {cancelled_count} tasks")

    def enabled_channels(self) -> list[Channel]:
        """Channels are enabled by the following rules:
        - Interfaces are enabled only if explicitly *included*.
        - Lifecycles are always enabled unless explicitly *excluded*.
        - Regular channels depend on the values of include and exclude.
        """
        included_channels = [
            name.strip() for name in self._enabled_channels if name.strip() and not name.strip().startswith("!")
        ]
        excluded_channels = {name.strip()[1:] for name in self._enabled_channels if name.strip().startswith("!")}

        if "all" in included_channels:
            return [
                channel
                for channel in self._channels.values()
                if channel.name not in excluded_channels and channel.enabled and not isinstance(channel, Interface)
            ]
        channels = [
            channel
            for name, channel in self._channels.items()
            if name in included_channels and name not in excluded_channels and channel.enabled
        ]
        if not any(not isinstance(channel, Lifecycle) for channel in channels):
            return channels
        enabled_names = {channel.name for channel in channels}
        channels.extend(
            channel
            for channel in self._channels.values()
            if channel.name not in enabled_names
            and channel.name not in excluded_channels
            and channel.enabled
            and isinstance(channel, Lifecycle)
        )
        return channels

    def _controller(self, session_id: str) -> SessionTurnController:
        controller = self._session_controllers.get(session_id)
        if controller is None:
            controller = SessionTurnController(session_id, self.framework.get_steering_inbox())
            self._session_controllers[session_id] = controller
        return controller

    def _drop_empty_controller(self, session_id: str) -> None:
        controller = self._session_controllers.get(session_id)
        if controller is None:
            return
        if controller.active() or controller.pending_queue:
            return
        self._session_controllers.pop(session_id, None)

    def _on_task_done(self, session_id: str, task: asyncio.Task) -> None:
        if batch := self._running.pop(task, None):
            batch.release()
        outcome: Outcome
        if task.cancelled():
            logger.info("channel.manager task cancelled session_id={}", session_id)
            outcome = "cancelled"
        else:
            outcome = "failed" if task.exception() is not None else "succeeded"
        controller = self._session_controllers.get(session_id)
        if controller is not None:
            controller.active_tasks.discard(task)
            self._schedule_pending(session_id)
            self._drop_empty_controller(session_id)
        self._notify_work(outcome)

    async def _dispatch(self, batch: MessageBatch) -> None:
        message = batch.take()
        if message is None:
            return
        if await self._admit_message(message, batch):
            self._schedule_message(message, batch)
        elif id(message) not in self._pending:
            batch.release()

    async def _admit_message(self, message: ChannelMessage, batch: MessageBatch | None = None) -> bool:
        raw_id = message.session_id
        try:
            session_id = await self.framework.resolve_session(message)
        except Exception as exc:
            logger.exception("channel.manager resolve_session failed")
            await self.framework._hook_runtime.notify_error(stage="resolve_session", error=exc, message=message)
            return False
        if batch is not None and not batch.live:
            return False
        if raw_id in self._session_handlers:
            self._resolved_sessions[raw_id] = session_id
        message.session_id = session_id
        controller = self._controller(session_id)
        state = self._admission_state(message, session_id)
        try:
            decision = await self.framework.admit_message(
                session_id=session_id,
                message=message,
                turn=controller.snapshot(state),
            )
        except Exception as exc:
            logger.exception("channel.manager admission hook failed")
            await self.framework._hook_runtime.notify_error(stage="admit_message", error=exc, message=message)
            decision = None
        try:
            if batch is not None and not batch.live:
                return False
            if decision is not None and decision.action == "steer" and controller.active():
                handled = await self.framework.steer_message(
                    message=message, session_id=session_id, state=state, reason=decision.reason
                )
                if handled or (batch is not None and not batch.live):
                    return False
            return self._apply_admission_decision(controller, message, decision, batch)
        finally:
            self._drop_empty_controller(session_id)

    def _apply_admission_decision(
        self,
        controller: SessionTurnController,
        message: ChannelMessage,
        decision: AdmitDecision | None,
        batch: MessageBatch | None,
    ) -> bool:
        if decision is None or decision.action == "process":
            return True
        action = decision.action
        if action == "drop":
            logger.info(
                "channel.manager admission drop session_id={} reason={}",
                message.session_id,
                decision.reason,
            )
            return False
        if action in {"follow_up", "steer"}:
            return self._queue_pending(controller, message, decision.reason, batch)
        logger.warning("channel.manager admission unknown action={} session_id={}", action, message.session_id)
        return True

    def _queue_pending(
        self,
        controller: SessionTurnController,
        message: ChannelMessage,
        reason: str | None,
        batch: MessageBatch | None,
    ) -> bool:
        if not controller.active():
            return True
        controller.add_pending(message)
        if batch is not None:
            self._pending[id(message)] = batch
        logger.info(
            "channel.manager admission follow_up session_id={} pending_count={} reason={}",
            message.session_id,
            len(controller.pending_queue),
            reason,
        )
        return False

    def _schedule_message(self, message: ChannelMessage, batch: MessageBatch | None = None) -> asyncio.Task:
        controller = self._controller(message.session_id)
        task = asyncio.create_task(self._run_message(message))
        task.add_done_callback(functools.partial(self._on_task_done, message.session_id))
        if batch is not None:
            self._running[task] = batch
        controller.active_tasks.add(task)
        return task

    def _schedule_pending(self, session_id: str) -> None:
        controller = self._session_controllers.get(session_id)
        if controller is None or controller.active():
            return
        message = controller.pop_pending()
        if message is not None:
            self._schedule_message(message, self._pending.pop(id(message), None))

    @staticmethod
    def _admission_state(message: Envelope, session_id: str) -> TurnState:
        state: TurnState = {"session_id": session_id}
        context = field_of(message, "context", {})
        if isinstance(context, dict) and (thread_id := context.get("thread_id")):
            state["_runtime_thread_id"] = thread_id
        return state

    async def _run_message(self, message: ChannelMessage) -> None:
        token = _owning_task.set(asyncio.current_task())
        try:
            result = await self.framework.process_inbound(message, self._stream_output)
            state = getattr(result, "state", {"session_id": message.session_id})
            await self._promote_steering_to_pending(message.session_id, state)
        finally:
            _owning_task.reset(token)

    async def _promote_steering_to_pending(self, session_id: str, state: TurnState) -> None:
        from bub.builtin.subagents import SUBAGENT_CHANNEL, render_notification, subagent_manager

        messages: list[Envelope] = []
        steering_inbox = self.framework.get_steering_inbox()
        if steering_inbox is not None:
            messages.extend(await steering_inbox.drain_messages(state))
        for task in subagent_manager.collect_notifications(state):
            context = {"thread_id": task._parent_thread_id} if task._parent_thread_id else {}
            messages.append(
                ChannelMessage(
                    session_id=session_id,
                    channel=SUBAGENT_CHANNEL,
                    chat_id=task.task_id,
                    content=render_notification(task),
                    context=context,
                )
            )
        if not messages:
            return
        controller = self._controller(session_id)
        for message in messages:
            controller.add_pending(message)
        logger.info(
            "channel.manager queued remaining steering session_id={} pending_count={} steering_count={}",
            session_id,
            len(controller.pending_queue),
            len(messages),
        )

    async def listen_and_run(self) -> None:
        stop_event = asyncio.Event()
        self.framework.bind_channel_router(self)
        async with self.framework.running():
            started_channels: list[Channel] = []
            self._started_channels = started_channels
            try:
                for channel in self.enabled_channels():
                    await channel.start(stop_event)
                    started_channels.append(channel)
                self._notify_work()
                logger.info("channel.manager started listening")
                try:
                    while True:
                        batch = await wait_until_stopped(self._messages.get(), stop_event)
                        await self._dispatch(batch)
                        self._admitting = not self._messages.empty()
                        self._notify_work()
                except asyncio.CancelledError:
                    logger.info("channel.manager received shutdown signal")
                except Exception:
                    logger.exception("channel.manager error")
                    raise
            finally:
                self.framework.bind_channel_router(None)
                try:
                    await self.shutdown()
                finally:
                    self._started_channels = None
                    publication = self._work_publication
                    self._work_publication = None
                    if publication is not None:
                        await publication
                logger.info("channel.manager stopped")

    async def shutdown(self) -> None:
        for handler in self._session_handlers.values():
            handler.clear()
        self._session_handlers.clear()
        self._resolved_sessions.clear()
        self._pending.clear()
        count = 0
        for controller in list(self._session_controllers.values()):
            controller.clear_pending()
            for task in set(controller.active_tasks):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                count += 1
        self._session_controllers.clear()
        logger.info(f"channel.manager cancelled {count} in-flight tasks")
        channels = self._started_channels if self._started_channels is not None else self.enabled_channels()
        for channel in channels:
            await channel.stop()

    async def admit_channel_message(
        self,
        session_id: str,
        message: Envelope,
        turn: TurnSnapshot,
    ) -> AdmitDecision | None:
        channel_name = field_of(message, "channel")
        if channel_name is None:
            return None
        channel = self.get_channel(str(channel_name))
        if channel is None:
            return None
        return await channel.admit_message(session_id=session_id, message=message, turn=turn)
