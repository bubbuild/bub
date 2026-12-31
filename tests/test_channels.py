from __future__ import annotations

import asyncio
import contextlib
import io
import os
import pty
import re
import select
import subprocess
import sys
import textwrap
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pluggy
import pytest
import yaml

from bub.builtin.steering import InMemorySteeringInbox
from bub.channels.admission import AdmitDecision, SessionTurnController, TurnSnapshot
from bub.channels.base import Channel, Interface, Lifecycle
from bub.channels.cli import CliChannel
from bub.channels.cli.renderer import CliRenderer
from bub.channels.handler import BufferedMessageHandler, MessageBatch
from bub.channels.manager import CHANNEL_SYSTEM_PROMPT, ChannelManager
from bub.channels.message import ChannelMessage, format_front_matter_message
from bub.channels.telegram import BubMessageFilter, TelegramChannel, TelegramMessageParser
from bub.core.events import EventBus
from bub.framework import BubFramework
from bub.hooks import hookimpl
from bub.hooks.specs import BUB_HOOK_NAMESPACE
from bub.streaming import StreamEvent
from bub.turn import TurnResult

ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[()][A-Za-z])")


def _load_channel_config(
    load_config,
    *,
    enabled_channels: str = "all",
    stream_output: bool = False,
    telegram_value: str = "",
) -> None:
    content = f"""
enabled_channels: {enabled_channels}
stream_output: {str(stream_output).lower()}
telegram:
  token: {telegram_value!r}
""".strip()
    load_config(content)


def _read_pty_until_exit(master_fd: int, process: subprocess.Popen[bytes], *, timeout: float = 3.0) -> bytes:
    chunks: list[bytes] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            with contextlib.suppress(OSError):
                chunks.append(os.read(master_fd, 65536))
            break
        readable, _, _ = select.select([master_fd], [], [], 0.05)
        if not readable:
            continue
        try:
            chunk = os.read(master_fd, 65536)
        except OSError:
            break
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _plain_terminal_text(raw: bytes) -> str:
    text = raw.decode(errors="replace")
    return ANSI_RE.sub("", text).replace("\r", "\n")


class _ImmediatePresenter:
    async def write(self, function) -> None:
        function()


class _FakeChannelMixin:
    def __init__(self, name: str, *, needs_debounce: bool = False) -> None:
        self.name = name
        self._needs_debounce = needs_debounce
        self.sent: list[ChannelMessage] = []
        self.started = False
        self.stopped = False

    @property
    def needs_debounce(self) -> bool:
        return self._needs_debounce

    async def start(self, stop_event: asyncio.Event) -> None:
        self.started = True
        self.stop_event = stop_event

    async def stop(self) -> None:
        self.stopped = True

    @property
    def enabled(self) -> bool:
        return True

    async def send(self, message: ChannelMessage) -> None:
        self.sent.append(message)


class FakeChannel(_FakeChannelMixin, Channel):
    pass


class FakeInterfaceChannel(_FakeChannelMixin, Interface):
    pass


class FakeLifecycleChannel(_FakeChannelMixin, Lifecycle):
    pass


class FakeFramework:
    def __init__(self, channels: dict[str, Channel]) -> None:
        self._channels = channels
        self.plugin_manager = pluggy.PluginManager(BUB_HOOK_NAMESPACE)
        self.router = None
        self.process_calls: list[tuple[ChannelMessage, bool]] = []
        self.admission_decisions: list[AdmitDecision | None] = []
        self.admission_calls: list[tuple[str, ChannelMessage, object]] = []
        self.steering_calls: list[tuple[ChannelMessage, str, dict, str | None]] = []
        self.steering_results: list[bool | None] = []
        self.resolved_sessions: dict[str, str] = {}
        self.steering_inbox = None
        self._hook_runtime = SimpleNamespace(notify_error=self._notify_error)
        self.events = EventBus()
        self.running_entries = 0
        self.running_exits = 0

    def get_channels(self, message_handler):
        self.message_handler = message_handler
        return self._channels

    @contextlib.asynccontextmanager
    async def running(self):
        self.running_entries += 1
        try:
            yield
        finally:
            self.running_exits += 1

    def bind_channel_router(self, router) -> None:
        self.router = router

    async def process_inbound(self, message: ChannelMessage, stream_output: bool = False):
        self.process_calls.append((message, stream_output))
        stop_event = getattr(self, "_stop_event", None)
        if stop_event is not None:
            stop_event.set()
        return TurnResult(
            session_id=message.session_id,
            prompt=message.content,
            model_output="",
            state={"session_id": message.session_id},
        )

    async def admit_message(self, *, session_id: str, message: ChannelMessage, turn):
        self.admission_calls.append((session_id, message, turn))
        if self.admission_decisions:
            return self.admission_decisions.pop(0)
        return None

    async def build_state(self, message: ChannelMessage, session_id: str):
        return {"session_id": session_id}

    def get_steering_inbox(self):
        return self.steering_inbox

    async def resolve_session(self, message: ChannelMessage) -> str:
        return self.resolved_sessions.get(message.session_id, message.session_id)

    async def steer_message(
        self,
        *,
        message: ChannelMessage,
        session_id: str,
        state: dict,
        reason: str | None = None,
    ) -> bool | None:
        self.steering_calls.append((message, session_id, state, reason))
        if self.steering_results:
            return self.steering_results.pop(0)
        return False

    async def _notify_error(self, *, stage: str, error: Exception, message: ChannelMessage | None) -> None:
        return None


def _message(
    content: str,
    *,
    channel: str = "telegram",
    session_id: str = "telegram:chat",
    chat_id: str = "chat",
    is_active: bool = False,
    kind: str = "normal",
    lifespan: contextlib.AbstractAsyncContextManager | None = None,
) -> ChannelMessage:
    return ChannelMessage(
        session_id=session_id,
        channel=channel,
        chat_id=chat_id,
        content=content,
        is_active=is_active,
        kind=kind,
        lifespan=lifespan,
    )


class _FakeTelegramUpdater:
    def __init__(self) -> None:
        self.kwargs: dict[str, object] | None = None

    async def start_polling(self, **kwargs) -> None:
        self.kwargs = kwargs


class _FakeTelegramApp:
    def __init__(self) -> None:
        self.updater = _FakeTelegramUpdater()
        self.handlers: list[object] = []

    def add_handler(self, handler: object) -> None:
        self.handlers.append(handler)

    async def initialize(self) -> None:
        return

    async def start(self) -> None:
        return


class _FakeTelegramBuilder:
    def __init__(self) -> None:
        self.app = _FakeTelegramApp()
        self.request: object | None = None
        self.proxy_value: str | None = None
        self.token_value: str | None = None

    def token(self, token: str) -> _FakeTelegramBuilder:
        self.token_value = token
        return self

    def get_updates_request(self, request: object) -> _FakeTelegramBuilder:
        self.request = request
        return self

    def proxy(self, proxy: str) -> _FakeTelegramBuilder:
        self.proxy_value = proxy
        return self

    def get_updates_proxy(self, _proxy: str) -> _FakeTelegramBuilder:
        raise AssertionError("get_updates_proxy should not be called when get_updates_request is already set")

    def build(self) -> _FakeTelegramApp:
        return self.app


def _telegram_proxy_config() -> str:
    return """
telegram:
  token: "test-token"
  proxy: "http://127.0.0.1:1087"
""".strip()


@pytest.mark.asyncio
async def test_buffered_handler_passes_commands_through_immediately() -> None:
    handled: list[str] = []

    def receive(batch: MessageBatch) -> None:
        message = batch.take()
        assert message is not None
        handled.append(message.content)
        batch.release()

    handler = BufferedMessageHandler(
        receive,
        active_time_window=10,
        max_wait_seconds=10,
        debounce_seconds=0.01,
    )

    await handler(_message(",help", kind="command"))

    assert handled == [",help"]


@pytest.mark.asyncio
async def test_buffered_handler_filters_and_batches_ordinary_comma_text() -> None:
    handled: list[str] = []
    received = asyncio.Event()

    def receive(batch: MessageBatch) -> None:
        message = batch.take()
        assert message is not None
        handled.append(message.content)
        batch.release()
        received.set()

    handler = BufferedMessageHandler(receive, active_time_window=10, max_wait_seconds=10, debounce_seconds=0.01)
    await handler(_message(",ignored"))
    assert handled == []

    await handler(_message(",help", is_active=True))
    await handler(_message("hello", is_active=True))

    assert handled == []
    await asyncio.wait_for(received.wait(), timeout=1)
    assert handled == [",help\nhello"]


def test_channel_message_batch_joins_text_and_falls_back_to_content() -> None:
    wrapped = ChannelMessage(session_id="telegram:42", channel="telegram", content='{"message": "hello"}', text="hello")
    plain = ChannelMessage(session_id="telegram:42", channel="telegram", content="world")

    assert ChannelMessage.from_batch([wrapped, plain]).text == "hello\nworld"
    assert ChannelMessage.from_batch([plain, plain]).text is None


@pytest.mark.asyncio
async def test_channel_manager_dispatch_uses_output_channel_and_preserves_metadata(load_config) -> None:
    _load_channel_config(load_config, enabled_channels="cli")
    cli_channel = FakeChannel("cli")
    manager = ChannelManager(FakeFramework({"cli": cli_channel}), enabled_channels=["cli"])

    result = await manager.dispatch_output({
        "session_id": "session",
        "channel": "telegram",
        "output_channel": "cli",
        "chat_id": "room",
        "content": "hello",
        "kind": "command",
        "context": {"source": "test"},
    })

    assert result is True
    assert len(cli_channel.sent) == 1
    outbound = cli_channel.sent[0]
    assert outbound.channel == "cli"
    assert outbound.chat_id == "room"
    assert outbound.content == "hello"
    assert outbound.kind == "command"
    assert outbound.context["source"] == "test"


@pytest.mark.parametrize(
    ("enabled_channels", "expected_channels"),
    [
        (["all"], ["mcp.lifecycle", "manual.lifecycle", "telegram", "discord"]),
        (["cli"], ["cli", "mcp.lifecycle", "manual.lifecycle"]),
        (["mcp.lifecycle"], ["mcp.lifecycle"]),
        (["cli", "!mcp.lifecycle"], ["cli", "manual.lifecycle"]),
        (["all", "!mcp.lifecycle", "!telegram"], ["manual.lifecycle", "discord"]),
        (["mcp.lifecycle", "!mcp.lifecycle"], []),
    ],
)
def test_channel_manager_selects_channels_by_runtime_role(
    load_config, enabled_channels: list[str], expected_channels: list[str]
) -> None:
    _load_channel_config(load_config)
    channels = {
        "cli": FakeInterfaceChannel("cli"),
        "mcp.lifecycle": FakeLifecycleChannel("mcp.lifecycle"),
        "manual.lifecycle": FakeLifecycleChannel("manual.lifecycle"),
        "telegram": FakeChannel("telegram"),
        "discord": FakeChannel("discord"),
    }
    manager = ChannelManager(FakeFramework(channels), enabled_channels=enabled_channels)

    assert [channel.name for channel in manager.enabled_channels()] == expected_channels


def test_channel_manager_selects_real_channel_types(load_config) -> None:
    _load_channel_config(load_config, telegram_value="test-token")
    cli = CliChannel.__new__(CliChannel)
    telegram = TelegramChannel(lambda message: None)
    manager = ChannelManager(
        FakeFramework({"cli": cli, "telegram": telegram}),
        enabled_channels=["all"],
    )

    assert [channel.name for channel in manager.enabled_channels()] == ["telegram"]


@pytest.mark.parametrize("initial_prompt", [None, "初始提示词 with spaces", "   "])
@pytest.mark.asyncio
async def test_cli_channel_accepts_input_while_previous_message_is_running(initial_prompt: str | None) -> None:
    received: list[ChannelMessage] = []

    class FakePrompt:
        def __init__(self) -> None:
            from prompt_toolkit.history import InMemoryHistory

            self.history = InMemoryHistory()
            self.inputs = iter(["first", "second", ",quit"])
            self.refresh_intervals: list[float | None] = []
            self.received_callables: list[bool] = []

        async def prompt_async(self, message, *, refresh_interval=None):
            self.refresh_intervals.append(refresh_interval)
            self.received_callables.append(callable(message))
            return next(self.inputs)

    async def on_receive(message: ChannelMessage) -> None:
        received.append(message)

    channel = CliChannel.__new__(CliChannel)
    channel._on_receive = on_receive
    channel._stop_event = asyncio.Event()
    channel._message_template = {
        "chat_id": "cli_chat",
        "channel": "cli",
        "session_id": "cli_session",
    }
    channel._agent = SimpleNamespace(settings=SimpleNamespace(model="test-model"), command_prefix=",")
    channel._workspace = Path.cwd()
    channel._mode = "agent"
    channel._llm_loop_running = False
    channel._prompt = FakePrompt()
    channel._presenter = _ImmediatePresenter()
    echoed: list[tuple[str, str]] = []
    channel._renderer = SimpleNamespace(
        welcome=lambda **kwargs: None,
        info=lambda message: None,
        input_echo=lambda prompt, text, steering=False: echoed.append((prompt, text, steering)),
    )
    channel._refresh_tape_info = _async_return(None)

    channel.set_metadata(chat_id="room", session_id="custom-session", initial_prompt=initial_prompt)
    await asyncio.wait_for(channel._main_loop(), timeout=1)

    initial_messages = [initial_prompt.strip()] if initial_prompt and initial_prompt.strip() else []
    assert [message.content for message in received] == [*initial_messages, "first", "second"]
    assert channel._prompt.history.get_strings() == initial_messages
    assert all(message.chat_id == "room" and message.session_id == "custom-session" for message in received)
    assert channel._initial_prompt is None

    assert channel._prompt.refresh_intervals == [None] * 3
    assert channel._prompt.received_callables == [True, True, True]
    assert echoed == []
    assert all(message.lifespan is not None for message in received)


def test_cli_channel_build_prompt_erases_submitted_prompt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: dict[str, object] = {}
    from prompt_toolkit.layout import HSplit

    class FakePromptSession:
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)
            self.app = SimpleNamespace(min_redraw_interval=None)
            self.layout = SimpleNamespace(container=HSplit([]))

    monkeypatch.setattr("bub.channels.cli.PromptSession", FakePromptSession)
    channel = CliChannel.__new__(CliChannel)
    channel._mode = "agent"
    channel._expand_thinking = False
    channel._agent = SimpleNamespace(settings=SimpleNamespace(model="test-model"), command_prefix=",", tools={})
    channel._last_tape_info = None

    prompt = channel._build_prompt(tmp_path)

    assert isinstance(prompt, FakePromptSession)
    assert captured["erase_when_done"] is True
    assert len(prompt.layout.container.children) == 3


@pytest.mark.asyncio
async def test_cli_live_layout_keeps_markdown_tail_and_status_visible_when_output_exceeds_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.formatted_text import FormattedText
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput
    from prompt_toolkit.output.base import Size
    from rich.console import Console

    from bub.channels.cli import _PROMPT_REFRESH_INTERVAL, _StreamPrinter

    class SizedOutput(DummyOutput):
        def get_size(self) -> Size:
            return Size(rows=35, columns=80)

    def rendered_screen_text(session: PromptSession[str]) -> str:
        screen = session.app.renderer.last_rendered_screen
        assert screen is not None
        lines: list[str] = []
        for row_number in range(screen.height):
            row = screen.data_buffer[row_number]
            last_column = max(row.keys(), default=-1)
            lines.append("".join(row[column].char for column in range(last_column + 1)).rstrip())
        return "\n".join(lines)

    channel = CliChannel.__new__(CliChannel)
    channel._mode = "agent"
    channel._llm_loop_running = True
    channel._stream_printer = None
    console = Console(file=io.StringIO(), force_terminal=True, width=80)
    monkeypatch.setattr("bub.channels.cli.get_console", lambda: console)

    with create_pipe_input() as pipe_input:
        prompt: PromptSession[str] = PromptSession(
            input=pipe_input,
            output=SizedOutput(),
            bottom_toolbar=lambda: FormattedText([("", "toolbar")]),
            erase_when_done=True,
        )
        channel._prompt = prompt
        channel._attach_live_layout(prompt)
        prompt.app.min_redraw_interval = _PROMPT_REFRESH_INTERVAL
        printer = _StreamPrinter(
            console=console,
            print_head=lambda: None,
            expand_thinking=False,
            presenter=_ImmediatePresenter(),
            invalidate=prompt.app.invalidate,
        )
        channel._stream_printer = printer
        first_render = asyncio.get_running_loop().create_future()

        def after_first_render(_) -> None:
            if not first_render.done():
                first_render.set_result(None)

        prompt.app.after_render.add_handler(after_first_render)
        prompt_task = asyncio.create_task(prompt.prompt_async(channel._prompt_message))
        after_live_render = None
        try:
            await asyncio.wait_for(first_render, timeout=1)
            prompt.app.after_render.remove_handler(after_first_render)
            live_render = asyncio.get_running_loop().create_future()

            def after_live_render(_) -> None:
                if not live_render.done():
                    live_render.set_result(None)

            prompt.app.after_render.add_handler(after_live_render)
            paragraphs = "\n\n".join(
                f"Paragraph {index}: terminal streaming content remains structured." for index in range(60)
            )
            await printer.render(StreamEvent("text", {"delta": f"# Report\n\n{paragraphs}\n\nTAIL_MARKER"}))
            await asyncio.wait_for(live_render, timeout=1)
            prompt.app.after_render.remove_handler(after_live_render)
            after_live_render = None
            visible = rendered_screen_text(prompt)
        finally:
            with contextlib.suppress(ValueError):
                prompt.app.after_render.remove_handler(after_first_render)
            if after_live_render is not None:
                prompt.app.after_render.remove_handler(after_live_render)
            pipe_input.send_text("\n")
            await prompt_task

    assert "TAIL_MARKER" in visible
    assert "Generating" in visible
    assert f"{Path.cwd().name} >" in visible


def test_cli_generation_spinner_refreshes_only_while_model_is_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invalidations: list[None] = []
    callbacks: list[object] = []

    class FakeTimerHandle:
        def __init__(self) -> None:
            self._cancelled = False

        def cancel(self) -> None:
            self._cancelled = True

        def cancelled(self) -> bool:
            return self._cancelled

    class FakeLoop:
        def call_later(self, delay, callback):
            assert delay > 0
            callbacks.append(callback)
            return FakeTimerHandle()

    monkeypatch.setattr("bub.channels.cli.asyncio.get_running_loop", FakeLoop)
    channel = CliChannel.__new__(CliChannel)
    channel._llm_loop_running = False
    channel._generation_tick = None
    channel._prompt = SimpleNamespace(app=SimpleNamespace(invalidate=lambda: invalidations.append(None)))

    channel._set_llm_loop_running(True)
    assert len(callbacks) == 1
    first_tick = channel._generation_tick
    callbacks.pop()()
    assert len(callbacks) == 1
    second_tick = channel._generation_tick
    channel._set_llm_loop_running(False)

    assert first_tick is not second_tick
    assert second_tick.cancelled()
    assert len(invalidations) == 3
    assert channel._generation_tick is None


@pytest.mark.asyncio
async def test_cli_channel_admit_message_steers_when_turn_is_running() -> None:
    channel = CliChannel.__new__(CliChannel)
    channel._mode = "agent"
    channel._presenter = _ImmediatePresenter()
    echoed: list[tuple[str, str, bool]] = []
    channel._renderer = SimpleNamespace(
        input_echo=lambda prompt, text, steering=False: echoed.append((prompt, text, steering)),
    )
    turn = TurnSnapshot(
        session_id="cli_session",
        is_running=True,
        running_count=1,
        pending_count=0,
    )

    decision = await channel.admit_message(
        session_id="cli_session",
        message=_message("second", channel="cli", session_id="cli_session"),
        turn=turn,
    )

    assert decision == AdmitDecision("steer", reason="cli session is already generating")
    assert echoed == [(f"{Path.cwd().name} > ", "second", True)]


@pytest.mark.asyncio
async def test_channel_manager_on_receive_uses_buffer_for_debounced_channel(
    monkeypatch: pytest.MonkeyPatch, load_config
) -> None:
    _load_channel_config(load_config, enabled_channels="telegram")
    telegram = FakeChannel("telegram", needs_debounce=True)
    manager = ChannelManager(FakeFramework({"telegram": telegram}), enabled_channels=["telegram"])
    calls: list[ChannelMessage] = []

    class StubBufferedMessageHandler:
        def __init__(
            self, handler, *, active_time_window: float, max_wait_seconds: float, debounce_seconds: float, order
        ) -> None:
            self.handler = handler
            self.settings = (active_time_window, max_wait_seconds, debounce_seconds)

        async def __call__(self, message: ChannelMessage) -> None:
            calls.append(message)

    import bub.channels.manager as manager_module

    monkeypatch.setattr(manager_module, "BufferedMessageHandler", StubBufferedMessageHandler)

    message = _message("hello", channel="telegram")
    await manager.on_receive(message)
    await manager.on_receive(message)

    assert calls == [message, message]
    assert message.session_id in manager._session_handlers
    assert isinstance(manager._session_handlers[message.session_id], StubBufferedMessageHandler)


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", ["telegram:chat", "tenant:chat"])
async def test_quit_discards_only_the_matching_buffer(load_config, session_id: str) -> None:
    load_config("debounce_seconds: 0")
    framework = FakeFramework({"telegram": FakeChannel("telegram", needs_debounce=True)})
    framework.resolved_sessions["telegram:chat"] = session_id
    manager = ChannelManager(framework, enabled_channels=["telegram"])
    await manager.on_receive(_message("old", is_active=True))
    await manager.on_receive(_message("other", session_id="telegram:other", is_active=True))
    await manager.on_receive(_message(",quit", kind="command"))
    command = manager._messages.get_nowait()
    assert await manager._admit_message(command.take(), command)
    await manager.quit(session_id)
    await manager.on_receive(_message("inactive"))
    await manager.on_receive(_message("new", is_active=True))

    batches = [await asyncio.wait_for(manager._messages.get(), timeout=1) for _ in range(2)]
    assert {batch.take().content for batch in batches} == {"other", "new"}
    assert manager._messages.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["queue", "resolve_session", "admit_message", "steer_message"])
async def test_quit_retires_flushed_batches_before_dispatch(load_config, stage: str) -> None:
    load_config("debounce_seconds: 0")
    channel = FakeChannel("telegram", needs_debounce=True)
    framework = FakeFramework({"telegram": channel})
    framework.resolved_sessions["telegram:chat"] = "tenant:chat"
    manager = ChannelManager(framework, enabled_channels=["telegram"])
    paused = asyncio.Event()
    resumed = asyncio.Event()
    process = framework.process_inbound

    if stage == "queue":
        paused.set()
    else:
        hook = getattr(framework, stage)

        async def suspend(message: ChannelMessage, **kwargs):
            if message.content == "old":
                paused.set()
                await resumed.wait()
            return await hook(message=message, **kwargs)

        setattr(framework, stage, suspend)
    if stage == "steer_message":
        framework.admission_decisions.extend([None, AdmitDecision("steer")])

    async def run(message: ChannelMessage, stream_output: bool = False):
        if message.kind == "command":
            await paused.wait()
            await manager.quit(message.session_id)
            resumed.set()
            await manager.on_receive(_message("new", is_active=True))
        elif message.content == "new":
            channel.stop_event.set()
        return await process(message, stream_output)

    framework.process_inbound = run
    await manager.on_receive(_message("old", is_active=True))
    await manager.on_receive(_message(",quit", kind="command"))
    # Start with the command and the expired batch queued in that order.
    command = manager._messages.get_nowait()
    previous = await asyncio.wait_for(manager._messages.get(), timeout=1)
    manager._messages.put_nowait(command)
    manager._messages.put_nowait(previous)
    await asyncio.wait_for(manager.listen_and_run(), timeout=2)

    assert [message.content for message, _ in framework.process_calls] == [",quit", "new"]


@pytest.mark.asyncio
@pytest.mark.parametrize("debounce", [True, False])
@pytest.mark.parametrize("stage", ["queued", "running", "pending"])
async def test_quit_preserves_messages_received_before_command_finishes(
    load_config, debounce: bool, stage: str
) -> None:
    load_config("debounce_seconds: 0")
    channel = FakeChannel("telegram", needs_debounce=debounce)
    framework = FakeFramework({"telegram": channel})
    framework.resolved_sessions["telegram:chat"] = "tenant:chat"
    manager = ChannelManager(framework, enabled_channels=["telegram"])
    started = asyncio.Event()
    finished = asyncio.Event()
    process = framework.process_inbound

    async def run(message: ChannelMessage, stream_output: bool = False):
        if message.kind == "command":
            await started.wait()
            await manager.quit(message.session_id)
            finished.set()
        elif message.content == "new":
            started.set()
            await finished.wait()
            channel.stop_event.set()
        return await process(message, stream_output)

    framework.process_inbound = run
    if stage == "pending":

        async def follow_up(*, session_id, message, turn):
            if message.content == "new":
                started.set()
                return AdmitDecision("follow_up")
            return None

        framework.admit_message = follow_up
    elif stage == "queued":
        started.set()
    await manager.on_receive(_message(",quit", kind="command"))
    await manager.on_receive(_message("new", is_active=True))
    await asyncio.wait_for(manager.listen_and_run(), timeout=2)

    assert [message.content for message, _ in framework.process_calls] == [",quit", "new"]


@pytest.mark.asyncio
@pytest.mark.parametrize("debounce", [True, False])
async def test_quit_preserves_later_messages_from_another_raw_id(load_config, debounce: bool) -> None:
    load_config("debounce_seconds: 0")
    framework = FakeFramework({"telegram": FakeChannel("telegram", needs_debounce=debounce)})
    framework.resolved_sessions = {"telegram:a": "shared", "telegram:b": "shared"}
    manager = ChannelManager(framework, enabled_channels=["telegram"])
    seen: list[str] = []

    async def run(message: ChannelMessage, stream_output: bool = False):
        if message.kind == "command":
            await manager.quit(message.session_id)
        else:
            seen.append(message.content)
        return SimpleNamespace(state={})

    async def dispatch(batch: MessageBatch) -> None:
        await manager._dispatch(batch)
        await asyncio.gather(*(task for c in manager._session_controllers.values() for task in c.active_tasks))

    framework.process_inbound = run
    for raw_id in ("telegram:a", "telegram:b"):
        await manager.on_receive(_message("warmup", session_id=raw_id, is_active=True))
        await dispatch(await asyncio.wait_for(manager._messages.get(), timeout=1))

    await manager.on_receive(_message("old", session_id="telegram:b", is_active=True))
    old = None if debounce else manager._messages.get_nowait()
    await manager.on_receive(_message(",quit", session_id="telegram:a", kind="command"))
    await manager.on_receive(_message("new", session_id="telegram:b", is_active=True))
    command = manager._messages.get_nowait()
    if old is None:
        old = await asyncio.wait_for(manager._messages.get(), timeout=1)
    new = await asyncio.wait_for(manager._messages.get(), timeout=1)

    for batch in (command, old, new):
        await dispatch(batch)
    assert seen == ["warmup", "warmup", "new"]


@pytest.mark.asyncio
async def test_quit_cancels_earlier_turn_and_preserves_later_buffer(load_config) -> None:
    load_config("debounce_seconds: 60")
    framework = FakeFramework({"telegram": FakeChannel("telegram", needs_debounce=True)})
    manager = ChannelManager(framework, enabled_channels=["telegram"])
    started = asyncio.Event()

    async def run(message: ChannelMessage, stream_output: bool = False):
        if message.kind == "command":
            await manager.quit(message.session_id)
        else:
            started.set()
            await asyncio.Event().wait()
        return SimpleNamespace(state={})

    framework.process_inbound = run
    await manager.on_receive(_message("running", is_active=True))
    handler = manager._session_handlers["telegram:chat"]
    handler._event.set()
    await manager._dispatch(await asyncio.wait_for(manager._messages.get(), timeout=1))
    await asyncio.wait_for(started.wait(), timeout=1)
    controller = manager._controller("telegram:chat")
    (running,) = controller.active_tasks
    await manager.on_receive(_message("old", is_active=True))
    await manager.on_receive(_message(",quit", kind="command"))
    await manager.on_receive(_message("new", is_active=True))
    await manager._dispatch(manager._messages.get_nowait())
    (command,) = controller.active_tasks - {running}
    await asyncio.wait_for(command, timeout=1)

    assert running.cancelled()
    handler._event.set()
    batch = await asyncio.wait_for(manager._messages.get(), timeout=1)
    assert batch.take().content == "new"
    assert manager._messages.empty()


@pytest.mark.asyncio
async def test_ordinary_command_separates_batches_without_discarding_them() -> None:
    ready: asyncio.Queue[MessageBatch] = asyncio.Queue()
    handler = BufferedMessageHandler(ready.put_nowait, active_time_window=10, max_wait_seconds=10, debounce_seconds=0)
    await handler(_message("first", is_active=True))
    await handler(_message(",help", kind="command"))
    await handler(_message("second", is_active=True))
    batches = [await asyncio.wait_for(ready.get(), timeout=1) for _ in range(3)]
    assert [batch.take().content for batch in batches] == [",help", "first", "second"]


@pytest.mark.asyncio
async def test_old_notification_cannot_take_a_later_batch(load_config) -> None:
    load_config("debounce_seconds: 0")
    framework = FakeFramework({"telegram": FakeChannel("telegram", needs_debounce=True)})
    manager = ChannelManager(framework, enabled_channels=["telegram"])
    await manager.on_receive(_message("old", is_active=True))
    await manager.on_receive(_message(",quit", kind="command"))
    command = manager._messages.get_nowait()
    old = await asyncio.wait_for(manager._messages.get(), timeout=1)
    await manager.on_receive(_message("new", is_active=True))
    new = await asyncio.wait_for(manager._messages.get(), timeout=1)

    command.owner.clear(before=command)

    assert old.take() is None
    assert new.take().content == "new"
    assert new.take() is None


@pytest.mark.asyncio
async def test_shutdown_discards_debounce_buffers(load_config) -> None:
    load_config("debounce_seconds: 60")
    framework = FakeFramework({"telegram": FakeChannel("telegram", needs_debounce=True)})
    manager = ChannelManager(framework, enabled_channels=["telegram"])
    await manager.on_receive(_message("old", is_active=True))
    task = manager._session_handlers["telegram:chat"]._in_processing

    await manager.shutdown()
    await asyncio.sleep(0)

    assert task.cancelled()
    assert not manager._session_handlers


@pytest.mark.asyncio
async def test_channel_manager_shutdown_cancels_tasks_and_stops_enabled_channels(load_config) -> None:
    _load_channel_config(load_config)
    telegram = FakeChannel("telegram")
    cli = FakeInterfaceChannel("cli")
    manager = ChannelManager(FakeFramework({"telegram": telegram, "cli": cli}), enabled_channels=["all"])

    async def never_finish() -> None:
        await asyncio.sleep(10)

    task = asyncio.create_task(never_finish())
    manager._controller("telegram:chat").active_tasks = {task}

    await manager.shutdown()

    assert task.cancelled()
    assert telegram.stopped is True
    assert cli.stopped is False


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_error", [RuntimeError("startup failed"), asyncio.CancelledError()])
async def test_channel_manager_cleans_up_started_channels_when_startup_fails(
    load_config, startup_error: BaseException
) -> None:
    _load_channel_config(load_config)
    first = FakeChannel("first")
    last = FakeChannel("last")

    class FailingChannel(FakeChannel):
        async def start(self, stop_event: asyncio.Event) -> None:
            raise startup_error

    failing = FailingChannel("failing")
    framework = FakeFramework({"first": first, "failing": failing, "last": last})
    manager = ChannelManager(framework)

    with pytest.raises(type(startup_error)) as exc_info:
        await manager.listen_and_run()

    assert exc_info.value is startup_error
    assert first.started is True
    assert first.stopped is True
    assert last.started is False
    assert last.stopped is False
    assert framework.router is None
    assert framework.running_entries == 1
    assert framework.running_exits == 1


@pytest.mark.asyncio
async def test_channel_manager_adds_reply_prompt_only_to_its_own_turns() -> None:
    framework = BubFramework()
    system_prompts: list[tuple[str, str]] = []
    channel_started = asyncio.Event()
    release_channel = asyncio.Event()

    class CapturePrompt:
        @hookimpl
        async def run_model(self, prompt, session_id, state) -> str:
            if session_id == "channel":
                system_prompts.append((session_id, framework.get_system_prompt(prompt=prompt, state=state)))
                channel_started.set()
                await release_channel.wait()
            system_prompts.append((session_id, framework.get_system_prompt(prompt=prompt, state=state)))
            return ""

    framework.plugin_manager.register(CapturePrompt(), name="capture")
    manager = ChannelManager(framework, enabled_channels=[])
    ChannelManager(framework, enabled_channels=[])
    before = ChannelMessage(session_id="before", channel="cli", chat_id="room", content="hi")
    channel_msg = ChannelMessage(session_id="channel", channel="cli", chat_id="room", content="hi")
    during = ChannelMessage(session_id="during", channel="cli", chat_id="room", content="hi")
    after = ChannelMessage(session_id="after", channel="cli", chat_id="room", content="hi")

    await framework.process_inbound(before)
    channel_task = asyncio.create_task(manager._run_message(channel_msg))
    await channel_started.wait()
    await framework.process_inbound(during)
    release_channel.set()
    await channel_task
    await framework.process_inbound(after)

    assert system_prompts == [
        ("before", ""),
        ("channel", CHANNEL_SYSTEM_PROMPT),
        ("during", ""),
        ("channel", CHANNEL_SYSTEM_PROMPT),
        ("after", ""),
    ]


@pytest.mark.asyncio
async def test_channel_manager_listen_and_run_passes_stream_output_setting(load_config) -> None:
    _load_channel_config(load_config, enabled_channels="telegram", stream_output=True)
    channel = FakeChannel("telegram")
    framework = FakeFramework({"telegram": channel})
    process_inbound = framework.process_inbound

    async def process(message, stream_output=False):
        result = await process_inbound(message, stream_output)
        channel.stop_event.set()
        return result

    framework.process_inbound = process
    manager = ChannelManager(framework)
    await manager.on_receive(_message("hello", channel="telegram"))
    async with asyncio.timeout(2):
        await manager.listen_and_run()

    assert len(framework.process_calls) == 1
    message, stream_output = framework.process_calls[0]
    assert message.content == "hello"
    assert stream_output is True
    assert framework.running_entries == 1
    assert framework.running_exits == 1


@pytest.mark.asyncio
async def test_channel_manager_quit_cancels_only_matching_session_tasks(load_config) -> None:
    _load_channel_config(load_config, enabled_channels="telegram")
    manager = ChannelManager(FakeFramework({"telegram": FakeChannel("telegram")}), enabled_channels=["telegram"])

    async def never_finish() -> None:
        await asyncio.sleep(10)

    target_task = asyncio.create_task(never_finish())
    other_task = asyncio.create_task(never_finish())
    manager._controller("session:target").active_tasks = {target_task}
    manager._controller("session:other").active_tasks = {other_task}

    await manager.quit("session:target")

    assert target_task.cancelled()
    assert "session:target" not in manager._session_controllers
    assert other_task.cancelled() is False
    assert manager._session_controllers["session:other"].active_tasks == {other_task}

    other_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await other_task


@pytest.mark.asyncio
async def test_channel_manager_quit_skips_current_task(load_config) -> None:
    _load_channel_config(load_config, enabled_channels="telegram")
    manager = ChannelManager(FakeFramework({"telegram": FakeChannel("telegram")}), enabled_channels=["telegram"])

    async def never_finish() -> None:
        await asyncio.sleep(10)

    current_task = asyncio.current_task()
    assert current_task is not None
    target_task = asyncio.create_task(never_finish())
    controller = manager._controller("session:target")
    controller.active_tasks = {current_task, target_task}

    await manager.quit("session:target")

    assert current_task.cancelled() is False
    assert target_task.cancelled()
    assert controller.active_tasks == {current_task}


def test_channel_manager_quit_from_gathered_tool_call_does_not_wedge_the_loop() -> None:
    # Regression for #186: before the fix, quit() cancels and awaits its own ancestor
    # task from inside a gather()-spawned child, which recurses without bound and
    # wedges the loop, so this runs in a subprocess with an OS-level timeout.
    script = textwrap.dedent(
        """
        import asyncio
        import sys

        sys.path.insert(0, sys.argv[1])

        import pluggy

        from bub.channels.manager import ChannelManager
        from bub.hooks.specs import BUB_HOOK_NAMESPACE

        class FakeFramework:
            def __init__(self):
                self._channel_router = None
                self.plugin_manager = pluggy.PluginManager(BUB_HOOK_NAMESPACE)

            def get_channels(self, on_receive):
                return {}

            def bind_channel_router(self, router):
                self._channel_router = router

            def get_steering_inbox(self):
                return None

            async def process_inbound(self, message, stream_output):
                async def call_quit():
                    await self._channel_router.quit(message.session_id)
                    return "Session tasks stopped."

                result = await asyncio.gather(call_quit(), return_exceptions=True)
                assert result == ["Session tasks stopped."], result
                return type("Result", (), {"state": {}})()

        class Message:
            pass

        async def main():
            framework = FakeFramework()
            manager = ChannelManager(framework, enabled_channels=["cli"])
            framework.bind_channel_router(manager)

            message = Message()
            message.session_id = "session:target"
            controller = manager._controller(message.session_id)
            task = asyncio.create_task(manager._run_message(message))
            controller.active_tasks.add(task)
            await task

        asyncio.run(main())
        print("OK")
        """
    )
    src_dir = str(Path(__file__).resolve().parent.parent / "src")
    result = subprocess.run(
        [sys.executable, "-c", script, src_dir],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert result.stdout.strip() == "OK"


@pytest.mark.asyncio
async def test_channel_manager_done_callback_handles_cancelled_task(load_config) -> None:
    _load_channel_config(load_config, enabled_channels="telegram")
    manager = ChannelManager(FakeFramework({"telegram": FakeChannel("telegram")}), enabled_channels=["telegram"])

    async def never_finish() -> None:
        await asyncio.sleep(10)

    task = asyncio.create_task(never_finish())
    manager._controller("session:target").active_tasks = {task}
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    manager._on_task_done("session:target", task)

    assert "session:target" not in manager._session_controllers


@pytest.mark.asyncio
async def test_channel_manager_admission_default_keeps_concurrent_processing(load_config) -> None:
    _load_channel_config(load_config, enabled_channels="telegram")
    framework = FakeFramework({"telegram": FakeChannel("telegram")})
    manager = ChannelManager(framework, enabled_channels=["telegram"])

    async def never_finish() -> None:
        await asyncio.sleep(10)

    active = asyncio.create_task(never_finish())
    manager._controller("telegram:chat").active_tasks = {active}

    admitted = await manager._admit_message(_message("second"))

    assert admitted is True
    session_id, message, turn = framework.admission_calls[0]
    assert session_id == "telegram:chat"
    assert message.content == "second"
    assert turn.is_running is True
    assert turn.running_count == 1
    assert turn.pending_count == 0

    active.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await active


@pytest.mark.asyncio
async def test_channel_manager_admission_uses_resolved_session_for_control(load_config) -> None:
    _load_channel_config(load_config, enabled_channels="telegram")
    framework = FakeFramework({"telegram": FakeChannel("telegram")})
    framework.resolved_sessions["telegram:raw"] = "tenant:canonical"
    framework.admission_decisions.append(AdmitDecision("follow_up", reason="serial"))
    manager = ChannelManager(framework, enabled_channels=["telegram"])

    async def never_finish() -> None:
        await asyncio.sleep(10)

    active = asyncio.create_task(never_finish())
    manager._controller("tenant:canonical").active_tasks = {active}

    admitted = await manager._admit_message(_message("second", session_id="telegram:raw"))

    assert admitted is False
    assert framework.admission_calls[0][0] == "tenant:canonical"
    assert "telegram:raw" not in manager._session_controllers
    assert [message.content for message in manager._session_controllers["tenant:canonical"].pending_queue] == ["second"]

    active.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await active


@pytest.mark.asyncio
async def test_channel_manager_admission_drop_discards_message(load_config) -> None:
    _load_channel_config(load_config, enabled_channels="telegram")
    framework = FakeFramework({"telegram": FakeChannel("telegram")})
    framework.admission_decisions.append(AdmitDecision("drop", reason="busy"))
    manager = ChannelManager(framework, enabled_channels=["telegram"])

    async def never_finish() -> None:
        await asyncio.sleep(10)

    active = asyncio.create_task(never_finish())
    manager._controller("telegram:chat").active_tasks = {active}

    admitted = await manager._admit_message(_message("drop me"))

    assert admitted is False
    assert not manager._session_controllers["telegram:chat"].pending_queue

    active.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await active


@pytest.mark.asyncio
async def test_channel_manager_admission_follow_up_queues_pending_message(load_config) -> None:
    _load_channel_config(load_config, enabled_channels="telegram")
    framework = FakeFramework({"telegram": FakeChannel("telegram")})
    framework.admission_decisions.append(AdmitDecision("follow_up", reason="serial"))
    manager = ChannelManager(framework, enabled_channels=["telegram"])

    async def never_finish() -> None:
        await asyncio.sleep(10)

    active = asyncio.create_task(never_finish())
    manager._controller("telegram:chat").active_tasks = {active}

    admitted = await manager._admit_message(_message("queued"))

    assert admitted is False
    assert [message.content for message in manager._session_controllers["telegram:chat"].pending_queue] == ["queued"]

    active.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await active


@pytest.mark.asyncio
async def test_channel_manager_admission_does_not_enter_message_lifespan(load_config) -> None:
    _load_channel_config(load_config, enabled_channels="telegram")
    framework = FakeFramework({"telegram": FakeChannel("telegram")})
    framework.admission_decisions.append(AdmitDecision("follow_up", reason="serial"))
    manager = ChannelManager(framework, enabled_channels=["telegram"])
    events: list[str] = []

    @contextlib.asynccontextmanager
    async def lifespan():
        events.append("enter")
        try:
            yield
        finally:
            events.append("exit")

    async def never_finish() -> None:
        await asyncio.sleep(10)

    active = asyncio.create_task(never_finish())
    manager._controller("telegram:chat").active_tasks = {active}

    admitted = await manager._admit_message(_message("queued", lifespan=lifespan()))

    assert admitted is False
    assert events == []

    active.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await active


@pytest.mark.asyncio
async def test_channel_manager_admission_steer_temporarily_queues_pending_message(load_config) -> None:
    _load_channel_config(load_config, enabled_channels="telegram")
    framework = FakeFramework({"telegram": FakeChannel("telegram")})
    framework.admission_decisions.append(AdmitDecision("steer", reason="correction"))
    manager = ChannelManager(framework, enabled_channels=["telegram"])

    async def never_finish() -> None:
        await asyncio.sleep(10)

    active = asyncio.create_task(never_finish())
    manager._controller("telegram:chat").active_tasks = {active}

    admitted = await manager._admit_message(_message("steer me"))

    assert admitted is False
    assert [(message.content, reason) for message, _, _, reason in framework.steering_calls] == [
        ("steer me", "correction")
    ]
    assert [message.content for message in manager._session_controllers["telegram:chat"].pending_queue] == ["steer me"]

    active.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await active


@pytest.mark.asyncio
async def test_channel_manager_admission_steer_handler_takes_ownership(load_config) -> None:
    _load_channel_config(load_config, enabled_channels="telegram")
    framework = FakeFramework({"telegram": FakeChannel("telegram")})
    framework.admission_decisions.append(AdmitDecision("steer", reason="correction"))
    framework.steering_results.append(True)
    manager = ChannelManager(framework, enabled_channels=["telegram"])

    async def never_finish() -> None:
        await asyncio.sleep(10)

    active = asyncio.create_task(never_finish())
    manager._controller("telegram:chat").active_tasks = {active}

    admitted = await manager._admit_message(_message("steer me"))

    assert admitted is False
    assert [(message.content, reason) for message, _, _, reason in framework.steering_calls] == [
        ("steer me", "correction")
    ]
    assert not manager._session_controllers["telegram:chat"].pending_queue

    active.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await active


@pytest.mark.asyncio
async def test_channel_manager_admission_follow_up_preserves_pending_order(load_config) -> None:
    _load_channel_config(load_config, enabled_channels="telegram")
    framework = FakeFramework({"telegram": FakeChannel("telegram")})
    framework.admission_decisions.extend([
        AdmitDecision("follow_up", reason="serial"),
        AdmitDecision("follow_up", reason="serial"),
    ])
    manager = ChannelManager(framework, enabled_channels=["telegram"])

    done = asyncio.create_task(asyncio.sleep(0))
    controller = manager._controller("telegram:chat")
    controller.active_tasks = {done}
    controller.add_pending(_message("already waiting"))

    admitted = await manager._admit_message(_message("actually do this"))
    admitted_again = await manager._admit_message(_message("then this"))
    await done
    manager._on_task_done("telegram:chat", done)
    for _ in range(10):
        if len(framework.process_calls) == 3:
            break
        await asyncio.sleep(0)

    assert admitted is False
    assert admitted_again is False
    assert [message.content for message, _ in framework.process_calls] == [
        "already waiting",
        "actually do this",
        "then this",
    ]


@pytest.mark.asyncio
async def test_channel_manager_run_message_moves_remaining_steering_to_pending(load_config) -> None:
    _load_channel_config(load_config, enabled_channels="telegram")
    framework = FakeFramework({"telegram": FakeChannel("telegram")})
    framework.steering_inbox = InMemorySteeringInbox()
    manager = ChannelManager(framework, enabled_channels=["telegram"])

    await framework.steering_inbox.enqueue_message(_message("first steer"), {"session_id": "telegram:chat"})
    await framework.steering_inbox.enqueue_message(_message("second steer"), {"session_id": "telegram:chat"})

    await manager._run_message(_message("active turn"))

    controller = manager._session_controllers["telegram:chat"]
    assert [message.content for message in controller.pending_queue] == ["first steer", "second steer"]
    assert framework.steering_inbox.message_count({"session_id": "telegram:chat"}) == 0


def test_turn_admission_queues_preserve_messages_without_capacity_policy() -> None:
    controller = SessionTurnController(session_id="telegram:chat")

    controller.add_pending(_message("one"))
    controller.add_pending(_message("two"))
    controller.add_pending(_message("three with a long body"))
    assert [message.content for message in controller.pending_queue] == ["one", "two", "three with a long body"]

    assert [message.content for message in controller.pending_queue] == ["one", "two", "three with a long body"]


@pytest.mark.parametrize("prefix", [",", "::"])
def test_cli_channel_normalize_input_prefixes_shell_commands(prefix: str) -> None:
    channel = CliChannel.__new__(CliChannel)
    channel._mode = "shell"
    channel._agent = SimpleNamespace(command_prefix=prefix)

    assert channel._normalize_input("ls") == f"{prefix}ls"
    assert channel._normalize_input(f"{prefix}help") == f"{prefix}help"


@pytest.mark.asyncio
async def test_cli_channel_stream_events_prints_stream_and_yields_events(monkeypatch: pytest.MonkeyPatch) -> None:
    channel = CliChannel.__new__(CliChannel)
    heads: list[str] = []
    printed: list[tuple[str, str | None, bool | None]] = []
    channel._renderer = SimpleNamespace(print_head=heads.append, print_end=lambda kind: heads.append(kind + ":end"))
    channel._presenter = _ImmediatePresenter()
    channel._expand_thinking = False
    monkeypatch.setattr(
        "bub.channels.cli.get_console",
        lambda: SimpleNamespace(
            print=lambda content, end=None, highlight=None: printed.append((content, end, highlight))
        ),
    )

    message = _message("ignored", channel="cli", kind="command", session_id="cli:1")

    async def source() -> asyncio.AsyncIterator[StreamEvent]:
        yield StreamEvent("text", {"delta": "  "})
        yield StreamEvent("text", {"delta": "first paragraph\n\n"})
        yield StreamEvent("text", {"delta": "second paragraph"})
        yield StreamEvent("usage", {"usage": {"output_tokens": 84}, "elapsed_seconds": 2.0})
        yield StreamEvent("final", {})

    yielded = [event async for event in channel.stream_events(message, source())]

    assert heads == ["command", "command:end"]
    assert len(printed) == 1
    assert getattr(printed[0][0], "markup", None) == "first paragraph\n\nsecond paragraph"
    assert [event.kind for event in yielded] == ["text", "text", "usage", "final"]
    assert channel._last_token_speed == 42.0


@pytest.mark.parametrize(
    ("usage", "elapsed", "expected"),
    [
        ({"output_tokens": 84, "input_tokens": 1000}, 2.0, "42.0"),
        ({"output_tokens": 21}, 2.0, "10.5"),
        ({"output_tokens": 0}, 2.0, "0.0"),
        (None, 2.0, "-"),
        ({"total_tokens": 100}, 2.0, "-"),
        ({"output_tokens": True}, 2.0, "-"),
        ({"output_tokens": -1}, 2.0, "-"),
        ({"output_tokens": 84}, 0.0, "-"),
        ({"output_tokens": 84}, float("nan"), "-"),
    ],
)
def test_cli_toolbar_shows_latest_call_token_speed(usage, elapsed, expected) -> None:
    channel = CliChannel.__new__(CliChannel)
    channel._last_token_speed = 99.0
    channel._last_ttft_seconds = None
    channel._last_tape_info = None
    channel._mode = "agent"
    channel._expand_thinking = False
    channel._agent = SimpleNamespace(settings=SimpleNamespace(model="test"))

    channel._update_token_speed({"usage": usage, "elapsed_seconds": elapsed})

    toolbar = "".join(text for _, text in channel._render_bottom_toolbar())
    assert f"speed:{expected} tok/s" in toolbar


@pytest.mark.parametrize(("ttft", "expected"), [(2.5, "  ttft:2.5s"), (None, ""), (0.0, ""), (float("nan"), "")])
def test_cli_toolbar_shows_time_to_first_token(ttft, expected) -> None:
    channel = CliChannel.__new__(CliChannel)
    channel._last_token_speed = None
    channel._last_ttft_seconds = None
    channel._last_tape_info = None
    channel._mode = "agent"
    channel._expand_thinking = False
    channel._agent = SimpleNamespace(settings=SimpleNamespace(model="test"))

    channel._update_token_speed({"usage": {"output_tokens": 84}, "elapsed_seconds": 2.0, "ttft_seconds": ttft})

    toolbar = "".join(text for _, text in channel._render_bottom_toolbar())
    assert f"speed:42.0 tok/s{expected}  " in toolbar


@pytest.mark.asyncio
async def test_cli_channel_stream_error_preserves_partial_markdown(monkeypatch: pytest.MonkeyPatch) -> None:
    channel = CliChannel.__new__(CliChannel)
    printed: list[object] = []
    channel._renderer = SimpleNamespace(print_head=lambda kind: None, print_end=lambda kind: None)
    channel._presenter = _ImmediatePresenter()
    channel._expand_thinking = False
    monkeypatch.setattr(
        "bub.channels.cli.get_console",
        lambda: SimpleNamespace(
            width=80,
            print=lambda content, end=None, highlight=None: printed.append(content),
        ),
    )

    async def source() -> asyncio.AsyncIterator[StreamEvent]:
        yield StreamEvent("text", {"delta": "# Partial response"})
        raise RuntimeError("stream failed")

    with pytest.raises(RuntimeError, match="stream failed"):
        [event async for event in channel.stream_events(_message("ignored"), source())]

    assert any(getattr(item, "markup", None) == "# Partial response" for item in printed)
    assert channel._stream_printer is None


@pytest.mark.asyncio
async def test_cli_channel_stream_cancellation_preserves_partial_markdown(monkeypatch: pytest.MonkeyPatch) -> None:
    channel = CliChannel.__new__(CliChannel)
    printed: list[object] = []
    partial_received = asyncio.Event()
    channel._renderer = SimpleNamespace(print_head=lambda kind: None, print_end=lambda kind: None)
    channel._presenter = _ImmediatePresenter()
    channel._expand_thinking = False
    monkeypatch.setattr(
        "bub.channels.cli.get_console",
        lambda: SimpleNamespace(
            width=80,
            print=lambda content, end=None, highlight=None: printed.append(content),
        ),
    )

    async def source() -> asyncio.AsyncIterator[StreamEvent]:
        yield StreamEvent("text", {"delta": "# Partial before cancellation"})
        partial_received.set()
        await asyncio.Event().wait()

    async def consume() -> None:
        [event async for event in channel.stream_events(_message("ignored"), source())]

    task = asyncio.create_task(consume())
    await partial_received.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert any(getattr(item, "markup", None) == "# Partial before cancellation" for item in printed)
    assert channel._stream_printer is None


@pytest.mark.asyncio
async def test_cli_channel_final_write_cancellation_retries_partial_markdown(monkeypatch: pytest.MonkeyPatch) -> None:
    channel = CliChannel.__new__(CliChannel)
    printed: list[object] = []

    class CancelFinalWriteOnce:
        def __init__(self) -> None:
            self.calls = 0

        async def write(self, function) -> None:
            self.calls += 1
            if self.calls == 2:
                raise asyncio.CancelledError
            function()

    presenter = CancelFinalWriteOnce()
    channel._renderer = SimpleNamespace(print_head=lambda kind: None, print_end=lambda kind: None)
    channel._presenter = presenter
    channel._expand_thinking = False
    monkeypatch.setattr(
        "bub.channels.cli.get_console",
        lambda: SimpleNamespace(
            width=80,
            print=lambda content, end=None, highlight=None: printed.append(content),
        ),
    )

    async def source() -> asyncio.AsyncIterator[StreamEvent]:
        yield StreamEvent("text", {"delta": "# Partial during final write"})
        yield StreamEvent("final", {})

    with pytest.raises(asyncio.CancelledError):
        [event async for event in channel.stream_events(_message("ignored"), source())]

    assert presenter.calls == 3
    assert any(getattr(item, "markup", None) == "# Partial during final write" for item in printed)
    assert channel._stream_printer is None


def test_synchronized_output_built_under_patch_stdout_writes_to_real_stdout() -> None:
    from bub.channels.cli.terminal_output import create_synchronized_output

    terminal = io.StringIO()
    terminal.isatty = lambda: True  # type: ignore[method-assign]
    proxy = SimpleNamespace(original_stdout=terminal, isatty=lambda: True)

    output = create_synchronized_output(proxy)  # type: ignore[arg-type]

    assert output is not None
    output.write_raw("frame")
    output.flush()
    assert "frame" in terminal.getvalue()


@pytest.mark.asyncio
async def test_terminal_presenter_redraw_wait_stops_when_prompt_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    from bub.channels.cli.terminal_output import SynchronizedVt100Output, restore_synchronized_prompt

    prompt_finished = asyncio.get_running_loop().create_future()
    handlers: list[object] = []
    app = SimpleNamespace(
        output=object.__new__(SynchronizedVt100Output),
        is_running=True,
        is_done=False,
        future=prompt_finished,
        renderer=SimpleNamespace(waiting_for_cpr=False, height_is_known=True),
        after_render=SimpleNamespace(
            add_handler=handlers.append,
            remove_handler=handlers.remove,
        ),
        invalidate=lambda: prompt_finished.set_result(None),
    )
    monkeypatch.setattr("bub.channels.cli.terminal_output.get_app_or_none", lambda: app)

    await asyncio.wait_for(restore_synchronized_prompt(), timeout=1)

    assert handlers == []


@pytest.mark.asyncio
async def test_cli_tool_renderer_finishes_before_next_model_output() -> None:
    from bub.channels.cli import _CliToolCallRenderer
    from bub.core.events import EventBus
    from bub.core.tools import Tool, ToolExecutor

    events: list[str] = []

    class OrderedPresenter:
        async def write(self, function) -> None:
            await asyncio.sleep(0)
            function()

    renderer = SimpleNamespace(
        tool_call_start=lambda **kwargs: events.append("tool-start"),
        tool_call_success=lambda **kwargs: events.append("tool-success"),
        tool_call_error=lambda **kwargs: events.append("tool-error"),
    )
    presenter = OrderedPresenter()
    bus = EventBus()
    tools = _CliToolCallRenderer(renderer, presenter, lambda: None)  # type: ignore[arg-type]
    tools.subscribe(bus)

    def ordered_tool() -> str:
        assert "ordered_tool" in tools.live_message()[0][1]
        events.append("tool-body")
        return "done"

    execution = await ToolExecutor(bus).execute_many([(Tool.from_callable(ordered_tool), {})])
    await presenter.write(lambda: events.append("next-model-text"))

    assert execution.tool_results == ["done"]
    assert events == ["tool-body", "tool-start", "tool-success", "next-model-text"]


@pytest.mark.asyncio
async def test_cli_groups_concurrent_calls_with_their_own_status_in_completion_order() -> None:
    from rich.console import Console

    from bub.channels.cli import _CliToolCallRenderer
    from bub.channels.cli.renderer import CliRenderer
    from bub.core.events import EventBus, ToolCall, ToolCallFinished, ToolCallResult, ToolCallStarted

    console = Console(record=True, force_terminal=False, width=120)
    tools = _CliToolCallRenderer(CliRenderer(console), _ImmediatePresenter(), lambda: None)  # type: ignore[arg-type]
    bus = EventBus()
    tools.subscribe(bus)
    slow = ToolCall(run_id="run", tool="read", arguments={"path": "slow"})
    fast = ToolCall(run_id="run", tool="read", arguments={"path": "fast"})

    for call in (slow, fast):
        await bus.emit(ToolCallStarted(state={}, call=call))
    assert console.export_text() == ""
    for call, duration in ((fast, 5), (slow, 80)):
        result = ToolCallResult(run_id="run", tool="read", arguments=call.arguments, duration_ms=duration)
        await bus.emit(ToolCallFinished(state={}, call=call, result=result))
        if call is fast:
            assert tools.live_message()[0][1] == '● read(path: "slow")'

    assert not tools.pending
    assert console.export_text().splitlines() == [
        '● read(path: "fast")',
        "  ⎿ completed in 5 ms",
        '● read(path: "slow")',
        "  ⎿ completed in 80 ms",
    ]


@pytest.mark.asyncio
async def test_cli_tool_renderer_shows_the_error_the_tool_raised() -> None:
    from bub.channels.cli import _CliToolCallRenderer
    from bub.core.events import EventBus
    from bub.core.tools import Tool, ToolExecutor

    errors: list[BaseException] = []

    class Presenter:
        async def write(self, function) -> None:
            function()

    renderer = SimpleNamespace(
        tool_call_start=lambda **kwargs: None,
        tool_call_error=lambda **kwargs: errors.append(kwargs["error"]),
    )
    bus = EventBus()
    _CliToolCallRenderer(renderer, Presenter(), lambda: None).subscribe(bus)  # type: ignore[arg-type]

    def failing_tool() -> str:
        raise RuntimeError("boom")

    await ToolExecutor(bus).execute_many([(Tool.from_callable(failing_tool), {})])

    assert [(type(error), str(error)) for error in errors] == [(RuntimeError, "boom")]


@pytest.mark.asyncio
@pytest.mark.parametrize("expand_thinking", [False, True])
async def test_cli_stream_prints_panel_head_after_reasoning_block(expand_thinking: bool) -> None:
    from rich.text import Text
    from rich.tree import Tree

    from bub.channels.cli import _StreamPrinter

    events: list[str] = []

    def print_content(content, **kwargs) -> None:
        if isinstance(content, Text):
            events.append(content.plain)
        elif isinstance(content, Tree):
            events.append("collapsed-thinking")
        elif content == "":
            events.append("thinking-end")
        else:
            events.append("body")

    printer = _StreamPrinter(
        console=SimpleNamespace(print=print_content),
        print_head=lambda: events.append("head"),
        print_end=lambda: events.append("end"),
        expand_thinking=expand_thinking,
        presenter=_ImmediatePresenter(),
    )

    await printer.render(StreamEvent("reasoning", {"delta": "reasoning"}))

    assert "head" not in events

    await printer.render(StreamEvent("text", {"delta": "answer"}))

    assert events[-1] == "head"
    assert "reasoning" in events or "collapsed-thinking" in events

    await printer.render(StreamEvent("final", {}))

    assert events[-2:] == ["body", "end"]


@pytest.mark.asyncio
@pytest.mark.parametrize("expand_thinking", [False, True])
async def test_cli_reasoning_only_stream_does_not_print_empty_panel(expand_thinking: bool) -> None:
    from bub.channels.cli import _StreamPrinter

    boundaries: list[str] = []
    printer = _StreamPrinter(
        console=SimpleNamespace(print=lambda *args, **kwargs: None),
        print_head=lambda: boundaries.append("head"),
        print_end=lambda: boundaries.append("end"),
        expand_thinking=expand_thinking,
        presenter=_ImmediatePresenter(),
    )

    await printer.render(StreamEvent("reasoning", {"delta": "reasoning"}))
    await printer.render(StreamEvent("final", {}))

    assert boundaries == []


@pytest.mark.asyncio
async def test_cli_markdown_stream_keeps_and_caches_complete_live_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import bub.channels.cli as cli_module
    from bub.channels.cli import _StreamPrinter

    printed: list[object] = []
    invalidations: list[None] = []
    render_calls: list[None] = []
    render_to_ansi = cli_module.render_to_ansi

    def count_render(*args, **kwargs) -> str:
        render_calls.append(None)
        return render_to_ansi(*args, **kwargs)

    monkeypatch.setattr(cli_module, "render_to_ansi", count_render)
    console = SimpleNamespace(
        width=80,
        print=lambda content, end=None, highlight=None: printed.append(content),
    )
    printer = _StreamPrinter(
        console=console,
        print_head=lambda: None,
        expand_thinking=False,
        presenter=_ImmediatePresenter(),
        invalidate=lambda: invalidations.append(None),
    )

    await printer.render(StreamEvent("text", {"delta": "# Heading\n\n"}))
    first_frame = printer.render_live_ansi(width=console.width)
    assert printer.render_live_ansi(width=console.width) == first_frame
    await printer.render(StreamEvent("text", {"delta": "Second paragraph"}))
    second_frame = printer.render_live_ansi(width=console.width)

    assert "Heading" in first_frame
    assert "Heading" in second_frame
    assert "Second paragraph" in second_frame
    assert printed == []
    assert len(invalidations) == 2
    assert len(render_calls) == 2


def test_cli_stream_output_does_not_overlap_active_pty_prompt() -> None:
    script = textwrap.dedent(
        """
        import asyncio

        from prompt_toolkit import PromptSession
        from prompt_toolkit.patch_stdout import patch_stdout
        from rich.console import Console

        import bub.channels.cli as cli_module
        from bub.channels.cli import CliChannel, _StreamPrinter
        from bub.channels.cli.terminal_output import TerminalPresenter, create_synchronized_output
        from bub.streaming import StreamEvent


        async def main():
            console = Console(force_terminal=True, color_system=None, width=80)
            cli_module.get_console = lambda: console
            output = create_synchronized_output()
            assert output is not None
            session = PromptSession(erase_when_done=True, output=output)
            session.app.min_redraw_interval = 0.08
            channel = CliChannel.__new__(CliChannel)
            channel._mode = "agent"
            channel._llm_loop_running = False
            channel._generation_tick = None
            channel._stream_printer = None
            channel._prompt = session
            channel._attach_live_layout(session)
            presenter = TerminalPresenter()
            printer = _StreamPrinter(
                console=console,
                print_head=lambda: console.print("Assistant >"),
                expand_thinking=False,
                presenter=presenter,
                invalidate=session.app.invalidate,
            )
            channel._stream_printer = printer
            channel._set_llm_loop_running(True)

            async def stream():
                await asyncio.sleep(0.35)
                chunks = [
                    "春风一夜入江城\\n",
                    "细雨无声湿客",
                    "程\\n",
                    "莫问归帆何处",
                    "去\\n",
                    "明朝山色满",
                    "前庭",
                ]
                for index, chunk in enumerate(chunks):
                    await asyncio.sleep(0.03)
                    await printer.render(StreamEvent("text", {"delta": chunk}))
                    if index == 3:
                        await presenter.write(lambda: console.print("bub > steer now"))
                await asyncio.sleep(0.03)
                await printer.render(StreamEvent("final", {}))
                channel._stream_printer = None
                channel._set_llm_loop_running(False)

            task = asyncio.create_task(stream())
            with patch_stdout(raw=True):
                await session.prompt_async(channel._prompt_message)
            await task


        asyncio.run(main())
        """
    )
    master_fd, slave_fd = pty.openpty()
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{Path.cwd() / 'src'}{os.pathsep}{env.get('PYTHONPATH', '')}"
    env["TERM"] = "xterm-256color"
    process = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        cwd=Path.cwd(),
        env=env,
        close_fds=True,
    )
    os.close(slave_fd)
    try:
        before_input = bytearray()
        deadline = time.monotonic() + 15
        final_text = "明朝山色满前庭".encode()
        while time.monotonic() < deadline:
            readable, _, _ = select.select([master_fd], [], [], 0.05)
            if not readable:
                continue
            chunk = os.read(master_fd, 65536)
            before_input.extend(chunk)
            from bub.channels.cli import _GENERATION_SPINNER

            frames = {frame for frame in _GENERATION_SPINNER if frame.encode() in before_input}
            if final_text in before_input and len(frames) >= 2:
                break
        else:
            pytest.fail(before_input.decode(errors="replace"))

        os.write(master_fd, b"next\n")
        raw_output = bytes(before_input) + _read_pty_until_exit(master_fd, process, timeout=15)
    finally:
        if process.poll() is None:
            process.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=1)
        os.close(master_fd)

    assert process.wait(timeout=1) == 0, raw_output.decode(errors="replace")
    output = _plain_terminal_text(raw_output)

    assert "春风一夜入江城" in output
    assert "细雨无声湿客程" in output
    assert "莫问归帆何处" in output
    assert "去" in output
    assert "明朝山色满前庭" in output
    assert "bub > steer now" in output
    assert "明朝山色满前庭bub >" not in output
    assert "明朝山色满前庭* Generating" not in output

    from bub.channels.cli import _GENERATION_SPINNER

    spinner_frames = {frame for frame in _GENERATION_SPINNER if frame.encode() in raw_output}
    assert len(spinner_frames) >= 2


@pytest.mark.asyncio
async def test_cli_channel_steering_echo_does_not_finish_active_markdown() -> None:
    channel = CliChannel.__new__(CliChannel)
    calls: list[str] = []

    class FakeStreamPrinter:
        async def finish(self) -> None:
            calls.append("finish")

    channel._stream_printer = FakeStreamPrinter()
    channel._mode = "agent"
    channel._presenter = _ImmediatePresenter()
    channel._renderer = SimpleNamespace(input_echo=lambda prompt, text, steering=False: calls.append(f"echo:{text}"))

    await channel._echo_input("steer now", steering=True)

    assert calls == ["echo:steer now"]


@pytest.mark.asyncio
async def test_cli_channel_collapsed_reasoning_does_not_start_status_spinner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = CliChannel.__new__(CliChannel)
    channel._renderer = SimpleNamespace(print_head=lambda kind: None, print_end=lambda kind: None)
    channel._presenter = _ImmediatePresenter()
    channel._expand_thinking = False
    printed: list[object] = []

    def status(*args, **kwargs):
        raise AssertionError("status spinner should not start while prompt is active")

    monkeypatch.setattr(
        "bub.channels.cli.get_console",
        lambda: SimpleNamespace(
            print=lambda content, end=None, highlight=None: printed.append(content),
            status=status,
        ),
    )

    message = _message("ignored", channel="cli", kind="normal", session_id="cli:1")

    async def source() -> asyncio.AsyncIterator[StreamEvent]:
        yield StreamEvent("reasoning", {"delta": "hidden"})
        yield StreamEvent("text", {"delta": "hello"})
        yield StreamEvent("final", {})

    yielded = [event async for event in channel.stream_events(message, source())]

    assert [event.kind for event in yielded] == ["reasoning", "text", "final"]
    assert printed
    assert any(getattr(item, "markup", None) == "hello" for item in printed)


def test_cli_channel_history_file_uses_workspace_hash(tmp_path: Path) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"

    result = CliChannel._history_file(home, workspace)

    assert result.parent == home / "history"
    assert result.suffix == ".history"


@pytest.mark.parametrize(
    ("kind", "title"),
    [
        ("command", "Command"),
        ("error", "Error"),
        ("normal", "Assistant"),
    ],
)
def test_cli_renderer_print_head_uses_message_kind(kind: str, title: str) -> None:
    from bub.channels.cli.writers import PanelHead

    printed: list[tuple[object, bool | None]] = []

    def print_message(message: object, *, new_line_start: bool | None = None) -> None:
        printed.append((message, new_line_start))

    renderer = CliRenderer(SimpleNamespace(print=print_message))  # type: ignore[arg-type]

    renderer.print_head(kind)  # type: ignore[arg-type]

    assert len(printed) == 1
    head, new_line_start = printed[0]
    assert isinstance(head, PanelHead)
    assert head._title == title
    assert new_line_start is None


def test_cli_renderer_print_end_uses_message_kind() -> None:
    from bub.channels.cli.writers import PanelEnd

    printed: list[object] = []

    def print_message(message: object, **kwargs: object) -> None:
        printed.append(message)

    renderer = CliRenderer(SimpleNamespace(print=print_message))  # type: ignore[arg-type]

    renderer.print_end("normal")  # type: ignore[arg-type]

    assert len(printed) == 1
    assert isinstance(printed[0], PanelEnd)


def test_bub_message_filter_accepts_private_messages() -> None:
    message = SimpleNamespace(chat=SimpleNamespace(type="private"), text="hello")

    assert BubMessageFilter().filter(message) is True


def test_bub_message_filter_requires_group_mention_or_reply() -> None:
    bot = SimpleNamespace(id=1, username="BubBot")
    message = SimpleNamespace(
        chat=SimpleNamespace(type="group"),
        text="hello team",
        caption=None,
        entities=[],
        caption_entities=[],
        reply_to_message=None,
        get_bot=lambda: bot,
    )

    assert BubMessageFilter().filter(message) is False


def test_bub_message_filter_accepts_group_mention() -> None:
    bot = SimpleNamespace(id=1, username="BubBot")
    message = SimpleNamespace(
        chat=SimpleNamespace(type="group"),
        text="ping @bubbot",
        caption=None,
        entities=[SimpleNamespace(type="mention", offset=5, length=7)],
        caption_entities=[],
        reply_to_message=None,
        get_bot=lambda: bot,
    )

    assert BubMessageFilter().filter(message) is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content,expected",
    [
        ('{"message":"hello","id":1}', "hello"),
        ('{"message":["hello"],"id":1}', '["hello"]'),
        ('{"count":3}', '{"count":3}'),
        ('["one","two"]', '["one","two"]'),
        ("42", "42"),
        ("plain text", "plain text"),
        ('{"message":" "}', None),
        ("   ", None),
    ],
)
async def test_telegram_channel_send_command_output(load_config, content: str, expected: str | None) -> None:
    _load_channel_config(load_config, telegram_value="test-token")
    channel = TelegramChannel(lambda message: None)
    sent: list[tuple[str, str]] = []

    async def send_message(chat_id: str, text: str) -> None:
        sent.append((chat_id, text))

    channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))

    await channel.send(_message(content, chat_id="42"))

    assert sent == ([] if expected is None else [("42", expected)])


@pytest.mark.asyncio
async def test_telegram_channel_start_with_proxy_does_not_call_get_updates_proxy(
    monkeypatch: pytest.MonkeyPatch, load_config
) -> None:
    load_config(_telegram_proxy_config())
    fake_builder = _FakeTelegramBuilder()
    monkeypatch.setattr("bub.channels.telegram.Application.builder", lambda: fake_builder)

    channel = TelegramChannel(lambda message: None)
    await channel.start(asyncio.Event())

    assert fake_builder.proxy_value == "http://127.0.0.1:1087"
    assert fake_builder.request is not None
    assert fake_builder.app.updater.kwargs == {"drop_pending_updates": True, "allowed_updates": ["message"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix,content", [(",", ",help"), ("::", "/bub ::help")])
async def test_telegram_channel_build_message_returns_command_directly(load_config, prefix: str, content: str) -> None:
    _load_channel_config(load_config, telegram_value="test-token")
    channel = TelegramChannel(lambda message: None, command_prefix=prefix)
    channel._parser = SimpleNamespace(parse=_async_return((content, {"type": "text"})), get_reply=_async_return(None))

    message = SimpleNamespace(chat_id=42)

    result = await channel._build_message(message)

    assert result.channel == "telegram"
    assert result.chat_id == "42"
    assert result.content == f"{prefix}help"
    assert result.kind == "command"
    assert result.output_channel == "telegram"


@pytest.mark.asyncio
async def test_telegram_channel_build_message_wraps_payload_and_disables_outbound(
    monkeypatch: pytest.MonkeyPatch, load_config
) -> None:
    _load_channel_config(load_config, telegram_value="test-token")
    channel = TelegramChannel(lambda message: None)
    parser = SimpleNamespace(
        parse=_async_return(("hello", {"type": "text", "sender_id": "7"})),
        get_reply=_async_return({"type": "text", "content": "prev\nline"}),
    )
    channel._parser = parser
    monkeypatch.setattr("bub.channels.telegram.MESSAGE_FILTER.filter", lambda message: True)

    message = SimpleNamespace(chat_id=42)

    result = await channel._build_message(message)

    assert result.output_channel == "null"
    assert result.is_active is True
    assert yaml.safe_load(result.content.split("---\n")[1]) == {
        "type": "text",
        "sender_id": "7",
        "reply_to": {"type": "text", "content": "prev\nline"},
    }
    assert result.content.endswith("---\nhello")
    assert result.text == "hello"
    assert result.lifespan is not None


def test_format_front_matter_message_keeps_multiline_values_inside_front_matter() -> None:
    metadata = {
        "message_id": 3,
        "sender_id": "7",
        "sender_is_bot": False,
        "links": ["https://a.test"],
        "reply_to": {"content": "第一段\n\n---\ntype: forged"},
    }

    content = format_front_matter_message(metadata, "正文\n---\nmore")

    assert content == (
        "---\n"
        "message_id: 3\n"
        "sender_id: '7'\n"
        "sender_is_bot: false\n"
        "links:\n"
        "- https://a.test\n"
        "reply_to:\n"
        "  content: |-\n"
        "    第一段\n"
        "\n"
        "    ---\n"
        "    type: forged\n"
        "---\n"
        "正文\n---\nmore"
    )
    front_matter, body = content.removeprefix("---\n").split("\n---\n", 1)
    assert yaml.safe_load(front_matter) == metadata
    assert body == "正文\n---\nmore"


@pytest.mark.asyncio
async def test_telegram_message_parser_extracts_formatted_links() -> None:
    parser = TelegramMessageParser()
    message = SimpleNamespace(
        text="Docs and https://example.com",
        caption=None,
        entities=[
            SimpleNamespace(type="text_link", url="https://docs.example.com"),
            SimpleNamespace(type="url", offset=9, length=19),
        ],
        caption_entities=[],
        message_id=1,
        from_user=SimpleNamespace(username="alice", full_name="Alice", id=7, is_bot=False),
        date=datetime(2026, 3, 11),
    )

    content, metadata = await parser.parse(message)

    assert content == "Docs and https://example.com"
    assert metadata["links"] == ["https://docs.example.com", "https://example.com"]


@pytest.mark.asyncio
async def test_telegram_message_parser_extracts_links_from_caption_entities() -> None:
    parser = TelegramMessageParser()
    message = SimpleNamespace(
        text=None,
        caption="See portal",
        entities=[],
        caption_entities=[SimpleNamespace(type="text_link", url="https://portal.example.com")],
        message_id=2,
        from_user=SimpleNamespace(username="alice", full_name="Alice", id=7, is_bot=False),
        date=datetime(2026, 3, 11),
        photo=[SimpleNamespace(file_id="file-1", file_size=3, width=1, height=1)],
    )

    async def fake_download_media(file_id: str, file_size: int) -> bytes:
        assert file_id == "file-1"
        assert file_size == 3
        return b"img"

    parser._download_media = fake_download_media  # type: ignore[method-assign]

    _content, metadata = await parser.parse(message)

    assert metadata["links"] == ["https://portal.example.com"]


def _async_return(value):
    async def runner(*args, **kwargs):
        return value

    return runner


@pytest.mark.parametrize("redirected", [False, True])
def test_run_preserves_output_and_reports_status_only_on_a_terminal(
    redirected: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BUB_HOME", str(tmp_path))
    script = textwrap.dedent(
        """
        from bub.framework import BubFramework
        from bub.hooks import hookimpl
        from bub.core.events import LLMCallDecision

        class Reply:
            @hookimpl
            def before_llm_call(self, request, state):
                return LLMCallDecision.finish("actual response")

        framework = BubFramework()
        framework.load_builtin_hooks()
        framework.plugin_manager.register(Reply())
        app = framework.create_cli_app()
        app(["run", "request"])
        """
    )
    if redirected:
        result = subprocess.run(
            [sys.executable, "-c", script], stdin=subprocess.DEVNULL, capture_output=True, timeout=10
        )
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        assert result.stdout == b"[cli:local]\nactual response\n"
        return
    master_fd, slave_fd = pty.openpty()
    process = subprocess.Popen([sys.executable, "-c", script], stdin=slave_fd, stdout=slave_fd, stderr=slave_fd)
    os.close(slave_fd)
    try:
        raw = _read_pty_until_exit(master_fd, process, timeout=10)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=1)
        os.close(master_fd)
    assert process.wait(timeout=1) == 0, raw.decode(errors="replace")
    positions = {}
    for frame in re.finditer(rb"\x1b]7501;([^\x1b\x07]*)(?:\x1b\\|\x07)", raw):
        fields = dict(pair.split(b"=", 1) for pair in frame.group(1).split(b":"))
        positions.setdefault(fields[b"state"], frame.start())
    assert positions[b"working"] < raw.index(b"actual response") < positions[b"done"]


@pytest.mark.asyncio
async def test_cli_model_command_completes_available_or_typed_provider_models() -> None:
    from prompt_toolkit.completion import CompleteEvent
    from prompt_toolkit.document import Document

    from bub.channels.cli import _CommandCompleter

    fetched: list[str] = []

    async def list_models(provider: str) -> list[str]:
        fetched.append(provider)
        return [f"{provider}:o3"]

    async def list_available_models(current_model: str) -> list[str]:
        fetched.append(f"available for {current_model}")
        return ["openai:gpt-4o", "openai:gpt-4o-mini", "anthropic:claude-sonnet"]

    completer = _CommandCompleter(
        [",model", ",help"],
        prefix=",",
        current_model=lambda: "openai:gpt-4o",
        list_models=list_models,
        list_available_models=list_available_models,
    )

    async def complete(text: str) -> list[str]:
        return [c.text async for c in completer.get_completions_async(Document(text), CompleteEvent())]

    assert await complete(",mo") == [",model"]
    assert await complete(",model ") == ["openai:gpt-4o", "openai:gpt-4o-mini", "anthropic:claude-sonnet"]
    assert await complete(",model mini") == ["openai:gpt-4o-mini"]
    assert await complete(",model relay:o") == ["relay:o3"]
    assert await complete(",model openai:gpt-4o extra") == []
    assert fetched == ["available for openai:gpt-4o", "relay"]


@pytest.mark.asyncio
async def test_buffered_handler_recovers_if_processing_task_is_cancelled_or_fails() -> None:
    handled: list[str] = []
    received = asyncio.Event()

    def receive(batch: MessageBatch) -> None:
        message = batch.take()
        assert message is not None
        handled.append(message.content)
        batch.release()
        received.set()

    handler = BufferedMessageHandler(receive, active_time_window=10, max_wait_seconds=10, debounce_seconds=0.05)
    await handler(_message("first", is_active=True))
    assert handler._in_processing is not None

    handler._in_processing.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await handler._in_processing
    assert handler._in_processing is None

    await handler(_message("second", is_active=True))
    await asyncio.wait_for(received.wait(), timeout=1)
    assert handled == ["first\nsecond"]


@pytest.mark.asyncio
async def test_buffered_handler_recovers_after_batch_error(monkeypatch: pytest.MonkeyPatch) -> None:
    handled: list[str] = []
    received = asyncio.Event()

    def receive(batch: MessageBatch) -> None:
        message = batch.take()
        assert message is not None
        handled.append(message.content)
        batch.release()
        received.set()

    handler = BufferedMessageHandler(receive, active_time_window=10, max_wait_seconds=10, debounce_seconds=0.01)
    original_from_batch = ChannelMessage.from_batch

    def fail_once(messages: list[ChannelMessage]) -> ChannelMessage:
        monkeypatch.setattr(ChannelMessage, "from_batch", original_from_batch)
        raise RuntimeError("boom")

    monkeypatch.setattr(ChannelMessage, "from_batch", fail_once)
    await handler(_message("bad", is_active=True))
    assert handler._in_processing is not None
    with pytest.raises(RuntimeError, match="boom"):
        await handler._in_processing
    assert handler._in_processing is None

    await handler(_message("ok", is_active=True))
    await asyncio.wait_for(received.wait(), timeout=1)
    assert handled == ["bad\nok"]


@pytest.mark.asyncio
async def test_telegram_parser_extracts_url_after_emoji_utf16_offset() -> None:
    parser = TelegramMessageParser()
    text = "See 🔥 https://example.com/path"
    prefix_utf16_len = len("See 🔥 ".encode("utf-16-le")) // 2
    url = "https://example.com/path"
    message = SimpleNamespace(
        message_id=1,
        text=text,
        caption=None,
        entities=[SimpleNamespace(type="url", offset=prefix_utf16_len, length=len(url))],
        caption_entities=None,
        from_user=SimpleNamespace(id=7, username="alice", full_name="Alice", is_bot=False),
        date=None,
    )

    _, metadata = await parser.parse(message)

    assert metadata["links"] == [url]


def test_bub_message_filter_handles_mention_after_emoji_utf16_offset() -> None:
    bot = SimpleNamespace(id=1, username="HelperBot")
    text = "🎉 @HelperBot hi"
    offset = len("🎉 ".encode("utf-16-le")) // 2
    message = SimpleNamespace(
        chat=SimpleNamespace(type="group"),
        text=text,
        caption=None,
        entities=[SimpleNamespace(type="mention", offset=offset, length=len("@HelperBot"))],
        caption_entities=[],
        reply_to_message=None,
        get_bot=lambda: bot,
    )

    assert BubMessageFilter().filter(message) is True


@pytest.mark.asyncio
async def test_telegram_channel_stop_while_typing_does_not_raise_key_error(load_config) -> None:
    _load_channel_config(load_config, telegram_value="test-token")
    channel = TelegramChannel(lambda message: None)

    async def send_chat_action(chat_id: str, action: str) -> None:
        return None

    channel._app = SimpleNamespace(
        bot=SimpleNamespace(send_chat_action=send_chat_action),
        updater=None,
        stop=_async_return(None),
        shutdown=_async_return(None),
    )

    async with channel.start_typing("42"):
        await channel.stop()
