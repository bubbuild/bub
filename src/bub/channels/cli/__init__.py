import asyncio
import contextlib
import math
import os
import sys
from collections.abc import AsyncGenerator, AsyncIterable, Awaitable, Callable, Iterable
from datetime import datetime
from functools import cached_property
from hashlib import md5
from pathlib import Path
from time import monotonic
from typing import Any, TypeGuard

from loguru import logger
from prompt_toolkit import PromptSession
from prompt_toolkit.completion import CompleteEvent, Completer, Completion, WordCompleter
from prompt_toolkit.data_structures import Point
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import ANSI, AnyFormattedText, FormattedText
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import ConditionalContainer, FormattedTextControl, HSplit, Window
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.patch_stdout import patch_stdout
from rich import get_console
from rich.spinner import Spinner
from rich.text import Text
from rich.tree import Tree

import bub
from bub.builtin.agent import BubAgent
from bub.builtin.settings import load_session_settings
from bub.channels.admission import AdmitDecision, TurnSnapshot
from bub.channels.base import Interface
from bub.channels.cli.ansi_bridge import render_to_ansi
from bub.channels.cli.renderer import CliRenderer, format_tool_call
from bub.channels.cli.terminal_output import (
    TerminalPresenter,
    create_synchronized_output,
)
from bub.channels.cli.writers import MarkdownWriter
from bub.channels.contracts import MessageHandler
from bub.channels.message import ChannelMessage
from bub.core.commands import strip_command_prefix
from bub.core.events import EventBus, ToolCallFinished, ToolCallStarted
from bub.core.tape import TapeInfo, session_tape_name
from bub.envelope import Envelope, field_of
from bub.program_resume import ProgramResume, bub_cli_argv
from bub.streaming import StreamEvent

_DOTS_SPINNER = Spinner("dots")
_GENERATION_SPINNER = tuple(_DOTS_SPINNER.frames)
_PROMPT_REFRESH_INTERVAL = _DOTS_SPINNER.interval / 1000.0


def _is_positive_number(value: Any) -> TypeGuard[float]:
    """Whether ``value`` can divide a token count, rejecting bools, negatives, and non-finite floats."""
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value) and value > 0


class _StreamPrinter:
    def __init__(
        self,
        *,
        console,
        print_head: Callable[[], None],
        expand_thinking: bool,
        presenter: TerminalPresenter,
        writer: MarkdownWriter | None = None,
        print_end: Callable[[], None] | None = None,
        invalidate: Callable[[], None] | None = None,
    ) -> None:
        self._console = console
        self._print_head = print_head
        self._print_end = print_end or (lambda: None)
        self._expand_thinking = expand_thinking
        self._presenter = presenter
        self._reasoning_chars = 0
        self._reasoning_streaming = False
        self._writer = writer or MarkdownWriter()
        self._invalidate = invalidate or (lambda: None)
        self._ansi_cache: tuple[int, str] | None = None
        self.head_printed = False

    async def render(self, event: StreamEvent) -> bool:
        if event.kind == "reasoning":
            await self._record_reasoning(str(event.data.get("delta", "")))
            return True

        if event.kind == "text":
            return await self._print_content(str(event.data.get("delta", "")))
        elif event.kind == "tool_call":
            await self._print_stream_boundary()
        elif event.kind == "final":
            await self.finish()
        return True

    async def _record_reasoning(self, reasoning: str) -> None:
        if not self._expand_thinking:
            self._reasoning_chars += len(reasoning)
            self._invalidate()
            return

        if not self._reasoning_streaming:
            await self._print(Text("[-] Thinking", style="dim"))
            self._reasoning_streaming = True
        await self._print(Text(reasoning, style="dim"), end="", highlight=False)

    async def _print_content(self, content: str) -> bool:
        if not (content.strip() or self.head_printed or self._reasoning_chars or self._reasoning_streaming):
            return False
        await self._close_reasoning_stream()
        await self._flush_reasoning()
        if content.strip() or self.head_printed:
            await self._ensure_head()
        await self._write_text(content)
        return True

    async def finish(self) -> None:
        await self._close_reasoning_stream()
        await self._flush_reasoning()
        if self._writer.has_content():
            await self._ensure_head()
            await self._flush_text()
        else:
            await self._ensure_panel_end()

    async def _print_stream_boundary(self) -> None:
        await self.finish()
        if self.head_printed:
            await self._print("")

    async def _ensure_head(self) -> None:
        if self.head_printed:
            return
        await self._presenter.write(self._print_head)
        self.head_printed = True

    async def _ensure_panel_end(self) -> None:
        if not self.head_printed:
            return
        await self._presenter.write(self._print_end)
        self.head_printed = False

    async def _close_reasoning_stream(self) -> None:
        if not self._reasoning_streaming:
            return
        await self._print("")
        self._reasoning_streaming = False

    async def _flush_reasoning(self) -> None:
        if self._reasoning_chars <= 0:
            return
        label = Text(f"[+] Thinking ({self._reasoning_chars} chars hidden)", style="dim")
        await self._print(Tree(label, guide_style="dim", expanded=False))
        self._reasoning_chars = 0

    async def _write_text(self, text: str) -> None:
        self._writer.append(text)
        self._ansi_cache = None
        self._invalidate()

    def render_live_ansi(self, *, width: int) -> str:
        if not self._writer.has_content():
            return ""
        if self._ansi_cache is None or self._ansi_cache[0] != width:
            rendered = render_to_ansi(self._writer.render_live(), width=width).rstrip("\n")
            self._ansi_cache = (width, rendered)
        return self._ansi_cache[1]

    def live_cursor_position(self, *, width: int) -> Point:
        rendered = self.render_live_ansi(width=width)
        return Point(x=0, y=max(0, len(rendered.splitlines()) - 1))

    def has_live_content(self) -> bool:
        return self._writer.has_content()

    async def _flush_text(self) -> None:
        finished = self._writer.render_final()
        if finished is None:
            return

        def commit() -> None:
            self._console.print(finished)
            self._writer.clear()
            self._print_end()
            self.head_printed = False

        await self._presenter.write(commit)
        self._ansi_cache = None
        self._invalidate()

    async def _print(self, *args: Any, **kwargs: Any) -> None:
        await self._presenter.write(lambda: self._console.print(*args, **kwargs))


class _CliToolCallRenderer:
    def __init__(self, renderer: CliRenderer, presenter: TerminalPresenter, invalidate: Callable[[], None]) -> None:
        self._renderer = renderer
        self._presenter = presenter
        self._invalidate = invalidate
        self.pending: list[ToolCallStarted] = []

    def subscribe(self, events: EventBus) -> None:
        events.on(ToolCallStarted, self.on_before_tool_call)
        events.on(ToolCallFinished, self.on_after_tool_call)

    async def on_before_tool_call(self, event: ToolCallStarted) -> None:
        # Keep the event because later hooks may replace its call.
        self.pending.append(event)
        self._invalidate()

    def live_message(self) -> FormattedText:
        calls = (format_tool_call(event.call.tool, event.call.arguments) for event in self.pending)
        return FormattedText([("ansimagenta", "\n".join(calls))])

    async def on_after_tool_call(self, event: ToolCallFinished) -> None:
        def commit() -> None:
            call, result = event.call, event.result
            self.pending[:] = [started for started in self.pending if started.call is not call]
            self._renderer.tool_call_start(name=call.tool, kwargs=call.arguments)
            if result.error is None:
                self._renderer.tool_call_success(name=result.tool, elapsed_ms=result.duration_ms)
            else:
                error = result.error.__cause__ or result.error
                self._renderer.tool_call_error(name=result.tool, error=error, elapsed_ms=result.duration_ms)

        await self._presenter.write(commit)
        self._invalidate()


class _CommandCompleter(Completer):
    """Complete command names, and after the model command, model specs.

    A typed ``provider:`` completes that provider's models; otherwise the models of every
    available provider, the current model's first. Each list is fetched once, in the
    background, and kept for the session.
    """

    def __init__(
        self,
        commands: Iterable[str],
        *,
        prefix: str,
        current_model: Callable[[], str],
        list_models: Callable[[str], Awaitable[list[str]]],
        list_available_models: Callable[[str], Awaitable[list[str]]],
    ) -> None:
        self._commands = WordCompleter(list(commands), ignore_case=True, sentence=True)
        self._model_command = f"{prefix}model "
        self._current_model = current_model
        self._list_models = list_models
        self._list_available_models = list_available_models
        self._models: dict[tuple[str, str], asyncio.Task[list[str]]] = {}

    def get_completions(self, document: Document, complete_event: CompleteEvent) -> Iterable[Completion]:
        if not document.text_before_cursor.startswith(self._model_command):
            yield from self._commands.get_completions(document, complete_event)

    async def get_completions_async(
        self, document: Document, complete_event: CompleteEvent
    ) -> AsyncGenerator[Completion, None]:
        text = document.text_before_cursor
        if not text.startswith(self._model_command):
            for completion in self._commands.get_completions(document, complete_event):
                yield completion
            return
        query = text.removeprefix(self._model_command).lstrip()
        if " " in query:
            return
        provider, separator, _ = query.partition(":")
        key = ("provider", provider) if separator else ("available", self._current_model())
        for spec in await self._cached_models(key):
            if query.lower() in spec.lower():
                yield Completion(spec, start_position=-len(query))

    async def _cached_models(self, key: tuple[str, str]) -> list[str]:
        task = self._models.get(key)
        if task is None:
            task = self._models[key] = asyncio.create_task(self._fetch(key))
        # Shielded so that typing on, which cancels this completion, does not cancel the fetch.
        return await asyncio.shield(task)

    async def _fetch(self, key: tuple[str, str]) -> list[str]:
        kind, name = key
        try:
            if kind == "provider":
                return await self._list_models(name)
            return await self._list_available_models(name)
        except Exception:
            return []


class CliChannel(Interface):
    """A simple CLI channel for testing and debugging."""

    name = "cli"
    _stop_event: asyncio.Event
    _initial_prompt: str | None = None
    _session_model: str | None = None
    _tool_renderer: _CliToolCallRenderer | None = None

    def __init__(self, on_receive: MessageHandler, get_agent: Callable[[], BubAgent], workspace: Path) -> None:
        self._on_receive = on_receive
        self._get_agent = get_agent
        self._message_template = {
            "chat_id": "cli_chat",
            "channel": self.name,
            "session_id": "cli_session",
        }
        self._mode = "agent"  # or "shell"
        self._expand_thinking = False
        self._llm_loop_running = False
        self._generation_tick: asyncio.TimerHandle | None = None
        self._main_task: asyncio.Task | None = None
        self._stream_printer: _StreamPrinter | None = None
        self._renderer = CliRenderer(get_console())
        self._presenter = TerminalPresenter()
        self._last_tape_info: TapeInfo | None = None
        self._last_token_speed: float | None = None
        self._last_ttft_seconds: float | None = None
        self._workspace = workspace
        self._resume_reporter = ProgramResume(sys.stdout)
        self._resume_command = bub_cli_argv()
        self._resume_workspace_explicit = False

    @cached_property
    def _agent(self) -> BubAgent:
        """The agent, created on first use, inside the framework's lifespan."""
        agent = self._get_agent()
        self._tool_renderer = _CliToolCallRenderer(self._renderer, self._presenter, self._invalidate_prompt)
        self._tool_renderer.subscribe(agent.events)
        return agent

    @cached_property
    def _prompt(self) -> PromptSession[str]:
        return self._build_prompt(self._workspace)

    def _suppress_logs(self) -> None:
        with contextlib.suppress(ValueError):
            logger.remove()

    async def _refresh_tape_info(self) -> None:
        tape = self._agent.tape(session_tape_name(self._message_template["session_id"], self._workspace))
        info = await tape.info()
        self._last_tape_info = info
        self._session_model = (await load_session_settings(tape)).get("model")

    def _current_model(self) -> str:
        return self._session_model or self._agent.settings.model

    async def _list_models(self, provider: str) -> list[str]:
        return await self._agent.settings.chat_model().list_models(provider)

    async def _list_available_models(self, current_model: str) -> list[str]:
        settings = self._agent.settings
        return await settings.chat_model().list_all_models(settings.model_providers(current_model))

    def set_metadata(
        self,
        session_id: str | None = None,
        chat_id: str | None = None,
        *,
        initial_prompt: str | None = None,
        workspace_explicit: bool | None = None,
    ) -> None:
        previous = (self._message_template["session_id"], self._message_template["chat_id"])
        if session_id is not None:
            self._message_template["session_id"] = session_id
        if chat_id is not None:
            self._message_template["chat_id"] = chat_id
        if workspace_explicit is not None:
            self._resume_workspace_explicit = workspace_explicit
        if initial_prompt is not None:
            self._initial_prompt = initial_prompt
        current = (self._message_template["session_id"], self._message_template["chat_id"])
        main_task = getattr(self, "_main_task", None)
        if current != previous and main_task is not None and not main_task.done():
            main_task.get_loop().create_task(self._presenter.write(self._report_resume))

    def _resume_argv(self) -> list[str]:
        argv = list(getattr(self, "_resume_command", None) or bub_cli_argv())
        if getattr(self, "_resume_workspace_explicit", False):
            argv.extend(["--workspace", str(self._workspace)])
        argv.extend(["chat", "--session-id", self._message_template["session_id"]])
        if self._message_template["chat_id"] != "local":
            argv.extend(["--chat-id", self._message_template["chat_id"]])
        return argv

    def _report_resume(self) -> None:
        reporter = getattr(self, "_resume_reporter", None)
        if reporter is None:
            return
        try:
            cwd = os.getcwd()
        except OSError:
            cwd = None
        reporter.report(self._resume_argv(), cwd=cwd)

    def _clear_resume(self) -> None:
        reporter = getattr(self, "_resume_reporter", None)
        if reporter is not None:
            reporter.clear()

    async def start(self, stop_event: asyncio.Event) -> None:
        self._suppress_logs()
        self._stop_event = stop_event
        self._main_task = asyncio.create_task(self._main_loop())

    async def stop(self) -> None:
        self._stop_generation_animation()
        if self._main_task is not None:
            self._main_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._main_task

    async def send(self, message: ChannelMessage) -> None:
        if message.kind != "error":
            return
        await self._presenter.write(lambda: self._renderer.error(message.content))

    async def _main_loop(self) -> None:
        prefix = self._agent.command_prefix
        self._report_resume()
        await self._presenter.write(
            lambda: self._renderer.welcome(
                model=self._agent.settings.model, workspace=str(self._workspace), command_prefix=prefix
            )
        )
        await self._refresh_tape_info()

        while not self._stop_event.is_set():
            try:
                if self._initial_prompt is not None:
                    raw = self._initial_prompt.strip()
                    self._initial_prompt = None
                    if raw:
                        self._prompt.history.append_string(raw)
                else:
                    with patch_stdout(raw=True):
                        raw = (await self._prompt.prompt_async(self._prompt_message)).strip()
            except KeyboardInterrupt:
                await self._presenter.write(lambda: self._renderer.info(f"Interrupted. Use '{prefix}quit' to exit."))
                continue
            except EOFError:
                self._clear_resume()
                break

            if not raw:
                continue
            if raw in {f"{prefix}quit", f"{prefix}exit"}:
                self._clear_resume()
                break
            if raw == f"{prefix}thinking":
                await self._echo_input(raw)
                await self._toggle_thinking()
                continue

            request = self._normalize_input(raw)

            message = ChannelMessage(
                session_id=self._message_template["session_id"],
                channel=self._message_template["channel"],
                chat_id=self._message_template["chat_id"],
                context={"thread_id": self._message_template["session_id"]},  # use the same thread_id for all messages
                content=request,
                kind="command" if strip_command_prefix(request, prefix) is not None else "normal",
                lifespan=self.message_lifespan(),
            )
            self._set_llm_loop_running(True)
            try:
                await self._on_receive(message)
            except Exception:
                self._set_llm_loop_running(False)
                raise

        self._stop_generation_animation()
        await self._presenter.write(lambda: self._renderer.info("Bye."))
        self._stop_event.set()

    @contextlib.asynccontextmanager
    async def message_lifespan(self) -> AsyncGenerator[None, None]:
        self._set_llm_loop_running(True)
        try:
            yield
        finally:
            await self._refresh_tape_info()
            self._set_llm_loop_running(False)

    def _normalize_input(self, raw: str) -> str:
        if self._mode != "shell":
            return raw
        if raw.startswith(self._agent.command_prefix):
            return raw
        return f"{self._agent.command_prefix}{raw}"

    def _prompt_message(self) -> AnyFormattedText:
        return FormattedText([("bold", self._prompt_label())])

    def _live_output_message(self) -> AnyFormattedText:
        stream_printer: _StreamPrinter | None = getattr(self, "_stream_printer", None)
        if stream_printer is None:
            return FormattedText([])
        return ANSI(stream_printer.render_live_ansi(width=get_console().width))

    def _live_output_cursor(self) -> Point:
        stream_printer: _StreamPrinter | None = getattr(self, "_stream_printer", None)
        if stream_printer is None:
            return Point(x=0, y=0)
        return stream_printer.live_cursor_position(width=get_console().width)

    def _has_live_output(self) -> bool:
        stream_printer: _StreamPrinter | None = getattr(self, "_stream_printer", None)
        return stream_printer is not None and stream_printer.has_live_content()

    def _is_generating(self) -> bool:
        return getattr(self, "_stream_printer", None) is not None or self._llm_loop_running

    def _generation_status(self) -> FormattedText:
        index = int(monotonic() / _PROMPT_REFRESH_INTERVAL) % len(_GENERATION_SPINNER)
        spinner = _GENERATION_SPINNER[index]
        return FormattedText([("blue", f"{spinner} Generating")])

    def _prompt_label(self) -> str:
        cwd = Path.cwd().name
        symbol = ">" if self._mode == "agent" else self._agent.command_prefix
        return f"{cwd} {symbol} "

    async def _echo_input(self, raw: str, steering: bool = False) -> None:
        await self._presenter.write(lambda: self._renderer.input_echo(self._prompt_label(), raw, steering=steering))

    async def stream_events(
        self, message: ChannelMessage, stream: AsyncIterable[StreamEvent]
    ) -> AsyncIterable[StreamEvent]:
        console = get_console()
        printer = _StreamPrinter(
            console=console,
            print_head=lambda: self._renderer.print_head(message.kind),
            print_end=lambda: self._renderer.print_end(message.kind),
            expand_thinking=self._expand_thinking,
            presenter=self._presenter,
            invalidate=self._invalidate_prompt,
        )
        self._stream_printer = printer
        self._invalidate_prompt()
        try:
            async for event in stream:
                if event.kind == "usage":
                    self._update_token_speed(event.data)
                if await printer.render(event):
                    yield event
        finally:
            try:
                await printer.finish()
            finally:
                if self._stream_printer is printer:
                    self._stream_printer = None
                    self._invalidate_prompt()

    def _update_token_speed(self, data: dict[str, Any]) -> None:
        usage = data.get("usage")
        tokens = usage.get("output_tokens") if isinstance(usage, dict) else None
        elapsed = data.get("elapsed_seconds")
        ttft = data.get("ttft_seconds")
        self._last_token_speed = None
        self._last_ttft_seconds = ttft if _is_positive_number(ttft) else None
        if _is_positive_number(elapsed) and isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0:
            self._last_token_speed = tokens / elapsed
        self._invalidate_prompt()

    def _build_prompt(self, workspace: Path) -> PromptSession[str]:
        kb = KeyBindings()

        @kb.add("c-x", eager=True)
        def _toggle_mode(event) -> None:
            self._mode = "shell" if self._mode == "agent" else "agent"
            event.app.invalidate()

        def _tool_sort_key(tool_name: str) -> tuple[str, str]:
            section, _, name = tool_name.rpartition(".")
            return (section, name)

        history_file = self._history_file(bub.home, workspace)
        history_file.parent.mkdir(parents=True, exist_ok=True)
        history = FileHistory(str(history_file))
        prefix = self._agent.command_prefix
        tool_names = sorted(
            [*(f"{prefix}{name}" for name in self._agent.tools), f"{prefix}thinking"], key=_tool_sort_key
        )
        completer = _CommandCompleter(
            tool_names,
            prefix=prefix,
            current_model=self._current_model,
            list_models=self._list_models,
            list_available_models=self._list_available_models,
        )
        prompt: PromptSession[str] = PromptSession(
            completer=completer,
            complete_while_typing=True,
            key_bindings=kb,
            history=history,
            bottom_toolbar=self._render_bottom_toolbar,
            erase_when_done=True,
            output=create_synchronized_output(),
        )
        self._attach_live_layout(prompt)
        prompt.app.min_redraw_interval = _PROMPT_REFRESH_INTERVAL
        return prompt

    def _attach_live_layout(self, prompt: PromptSession[str]) -> None:
        root = prompt.layout.container
        if not isinstance(root, HSplit):
            raise TypeError("PromptSession root layout must be an HSplit")
        live_output = Window(
            FormattedTextControl(
                self._live_output_message,
                show_cursor=False,
                get_cursor_position=self._live_output_cursor,
            ),
            height=Dimension(min=0, weight=1),
            wrap_lines=False,
            always_hide_cursor=True,
        )
        pending_tools = Window(
            FormattedTextControl(lambda: self._tool_renderer.live_message() if self._tool_renderer else ""),
            dont_extend_height=True,
            wrap_lines=True,
        )
        generation_status = Window(
            FormattedTextControl(self._generation_status),
            height=1,
            dont_extend_height=True,
        )
        root.children[0:0] = [
            ConditionalContainer(live_output, Condition(self._has_live_output)),
            ConditionalContainer(
                pending_tools, Condition(lambda: self._tool_renderer is not None and bool(self._tool_renderer.pending))
            ),
            ConditionalContainer(generation_status, Condition(self._is_generating)),
        ]

    def _render_bottom_toolbar(self) -> FormattedText:
        info = self._last_tape_info
        now = datetime.now().strftime("%H:%M")
        left = f"{now}  mode:{self._mode}"
        speed = self._last_token_speed
        speed_label = f"{speed:.1f} tok/s" if speed is not None else "- tok/s"
        ttft = self._last_ttft_seconds
        ttft_label = f"  ttft:{ttft:.1f}s" if ttft is not None else ""
        right = (
            f"speed:{speed_label}{ttft_label}  "
            f"model:{self._current_model()}  "
            f"entries:{field_of(info, 'entries', '-')} "
            f"last:{field_of(info, 'last_anchor', None) or '-'}"
        )
        return FormattedText([("", f"{left}  {right}")])

    async def _toggle_thinking(self) -> None:
        self._expand_thinking = not self._expand_thinking
        state = "expanded" if self._expand_thinking else "collapsed"
        await self._presenter.write(lambda: self._renderer.info(f"Thinking output is now {state}."))

    def _invalidate_prompt(self) -> None:
        with contextlib.suppress(Exception):
            self._prompt.app.invalidate()

    def _set_llm_loop_running(self, running: bool) -> None:
        if self._llm_loop_running == running:
            return
        self._llm_loop_running = running
        if running:
            self._schedule_generation_tick()
        else:
            self._stop_generation_animation()
            if self._tool_renderer is not None:
                self._tool_renderer.pending.clear()
        self._invalidate_prompt()

    def _schedule_generation_tick(self) -> None:
        if getattr(self, "_generation_tick", None) is not None:
            return
        self._generation_tick = asyncio.get_running_loop().call_later(
            _PROMPT_REFRESH_INTERVAL,
            self._tick_generation_status,
        )

    def _tick_generation_status(self) -> None:
        self._generation_tick = None
        if not self._llm_loop_running:
            return
        self._invalidate_prompt()
        self._schedule_generation_tick()

    def _stop_generation_animation(self) -> None:
        tick: asyncio.TimerHandle | None = getattr(self, "_generation_tick", None)
        if tick is not None:
            tick.cancel()
            self._generation_tick = None

    @staticmethod
    def _history_file(home: Path, workspace: Path) -> Path:
        workspace_hash = md5(str(workspace).encode("utf-8"), usedforsecurity=False).hexdigest()
        return home / "history" / f"{workspace_hash}.history"

    async def admit_message(
        self,
        session_id: str,
        message: Envelope,
        turn: TurnSnapshot,
    ) -> AdmitDecision | None:
        await self._echo_input(message.content, steering=turn.is_running)
        if not turn.is_running:
            return None
        return AdmitDecision("steer", reason="cli session is already generating")
