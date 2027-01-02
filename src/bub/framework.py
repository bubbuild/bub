"""Composable Bub framework runtime."""

from __future__ import annotations

import asyncio
import contextlib
import warnings
from collections.abc import AsyncGenerator, Generator
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pluggy
import typer
import typer.core
from loguru import logger

from bub import configure
from bub.application import CommandChanged, Outcome, cli_events
from bub.channels.admission import AdmitDecision, SteeringInbox, TurnSnapshot
from bub.channels.contracts import ChannelRouter, MessageHandler
from bub.core.events import Event, EventBus
from bub.core.sidecars import TapeSidecar
from bub.core.store import AsyncTapeStore, TapeStore
from bub.core.tape import Tape, TapeContext
from bub.core.tools import Tool, collect_tools
from bub.envelope import Envelope, content_of, field_of, unpack_batch
from bub.environment import ENVIRONMENT_STATE_KEY, Environment
from bub.errors import BubError, ErrorKind
from bub.hooks.interception import PluginAgentHooks
from bub.hooks.runtime import _SKIP_VALUE, HookRuntime
from bub.hooks.specs import BUB_HOOK_NAMESPACE, BubHookSpecs, hookimpl
from bub.model_selection import ModelOptions
from bub.prompt import UserContent, to_content, to_legacy_prompt
from bub.streaming import StreamState
from bub.turn import TurnResult, TurnState
from bub.utils import maybe_context_manager

if TYPE_CHECKING:
    import httpx2

    from bub.channels.base import Channel


@cache
def _default_config_file() -> Path:
    from bub import home

    return (home / "config.yml").resolve()


@dataclass(frozen=True)
class PluginStatus:
    is_success: bool
    detail: str | None = None
    distribution: str | None = None
    """The name of the distribution package providing the plugin."""
    version: str | None = None
    """The version of the distribution package providing the plugin."""


_ENTRY_POINT_TOOLS: dict[str, dict[str, Tool]] = {}
"""Tools collected while importing each entry point, by name, for loads that find its modules already imported."""


@dataclass(frozen=True)
class _DecoratedTools:
    """Provide the tools a plugin created with ``@tool`` while loading, as ``provide_tools`` would."""

    tools: tuple[Tool, ...]

    @hookimpl
    def provide_tools(self) -> list[Tool]:
        return list(self.tools)


def _distribution_of(entry_point: Any) -> dict[str, str | None]:
    dist = getattr(entry_point, "dist", None)
    if dist is None:
        return {"distribution": None, "version": None}
    return {"distribution": dist.name, "version": dist.version}


def _invoke_subcommand(ctx: typer.Context, name: str) -> None:
    """Run the subcommand ``name`` of ``ctx``'s group with its defaults, as if it had been typed."""
    group = ctx.command
    command = group.get_command(ctx, name) if isinstance(group, typer.core.TyperGroup) else None
    if command is None:
        return
    with command.make_context(name, [], parent=ctx) as sub_ctx:
        command.invoke(sub_ctx)


class BubFramework:
    """Minimal framework core. Everything grows from hook skills."""

    def __init__(self, config_file: Path | None = None) -> None:
        """Create a hook runtime and load the process-wide configuration file.

        The workspace initially points to the current directory. Register plugins
        or load builtin hooks before executing turns; construction does not load them.
        Without an explicit config file, read ``config.yml`` from ``bub.home``.
        """
        self.workspace = Path.cwd().resolve()
        self.config_file = (config_file if config_file is not None else _default_config_file()).resolve()
        self._plugin_manager = pluggy.PluginManager(BUB_HOOK_NAMESPACE)
        self._plugin_manager.add_hookspecs(BubHookSpecs)
        self._hook_runtime = HookRuntime(self._plugin_manager)
        self._agent_hooks = PluginAgentHooks(self._hook_runtime)
        self.events = EventBus()
        self._plugin_status: dict[str, PluginStatus] = {}
        self._channel_router: ChannelRouter | None = None
        self._tape_store: TapeStore | AsyncTapeStore | None = None
        self._steering_inbox: SteeringInbox | None = None
        self._environments: dict[str, Environment | None] = {}
        self._lifespan_stack: contextlib.AsyncExitStack | None = None
        self._http_client: httpx2.AsyncClient | None = None
        self._http_client_loop: asyncio.AbstractEventLoop | None = None
        self.default_command: str | None = None
        """CLI command run when ``bub`` is invoked without one; plugins set it from ``register_cli_commands``."""
        configure.load(self.config_file)

    @property
    def plugin_manager(self) -> pluggy.PluginManager:
        return self._plugin_manager

    def load_builtin_hooks(self) -> None:
        """Load Bub's builtin hook implementations."""
        from bub import __version__
        from bub.builtin.hook_impl import BuiltinImpl

        impl = BuiltinImpl(self)
        source = {"distribution": "bub", "version": __version__}

        try:
            self._plugin_manager.register(impl, name="builtin")
        except Exception as exc:
            self._plugin_status["builtin"] = PluginStatus(is_success=False, detail=str(exc), **source)
        else:
            self._plugin_status["builtin"] = PluginStatus(is_success=True, **source)

    def load_hooks(self) -> None:
        """Load builtin hooks, then plugins from the ``bub`` entry-point group.

        Callable entry points receive this framework. Failed plugins are recorded
        for diagnostics without preventing the remaining plugins from loading.

        A plugin without a ``provide_tools`` hook gets the tools it creates with ``@tool``
        while it loads or initializes as its ``provide_tools`` tools. This keeps plugins
        that relied on ``@tool`` registering their tools working; it is deprecated.
        """
        import importlib.metadata

        pending_plugins: list[tuple[importlib.metadata.EntryPoint, Any, dict[str, Tool]]] = []

        self.load_builtin_hooks()
        for entry_point in importlib.metadata.entry_points(group="bub"):
            source = _distribution_of(entry_point)
            try:
                with collect_tools() as tools:
                    plugin = entry_point.load()
            except Exception as exc:
                logger.warning(f"Failed to load plugin '{entry_point.name}': {exc}")
                self._plugin_status[entry_point.name] = PluginStatus(is_success=False, detail=str(exc), **source)
            else:
                if tools:
                    _ENTRY_POINT_TOOLS[entry_point.name] = tools
                pending_plugins.append((entry_point, plugin, dict(_ENTRY_POINT_TOOLS.get(entry_point.name, {}))))

        for entry_point, plugin, tools in pending_plugins:
            plugin_name = entry_point.name
            source = _distribution_of(entry_point)
            try:
                if callable(plugin):  # Support entry points that are classes
                    with collect_tools() as created:
                        plugin = plugin(self)
                    tools.update(created)
                self._plugin_manager.register(plugin, name=plugin_name)
                self._register_decorated_tools(plugin_name, plugin, tools)
            except Exception as exc:
                logger.warning(f"Failed to initialize plugin '{plugin_name}': {exc}")
                self._plugin_status[plugin_name] = PluginStatus(is_success=False, detail=str(exc), **source)
            else:
                self._plugin_status[plugin_name] = PluginStatus(is_success=True, **source)

    def _register_decorated_tools(self, plugin_name: str, plugin: object, tools: dict[str, Tool]) -> None:
        if not tools:
            return
        hooks = self._plugin_manager.get_hookcallers(plugin) or []
        if any(hook.name == "provide_tools" for hook in hooks):
            return
        warnings.warn(
            f"Plugin '{plugin_name}' relies on @tool registering its tools "
            f"({', '.join(tools)}); provide them with the provide_tools hook.",
            DeprecationWarning,
            stacklevel=3,
        )
        self._plugin_manager.register(_DecoratedTools(tuple(tools.values())), name=f"{plugin_name}.tools")

    def create_cli_app(self) -> typer.Typer:
        """Create CLI app by collecting commands from hooks. Can be used for custom CLI entry point."""
        import sys

        from bub.program_status import ProgramStatus

        app = typer.Typer(name="bub", help="A tiny agent runtime, composable with plugins", add_completion=False)

        @contextlib.contextmanager
        def command_events() -> Generator[None, None, None]:
            outcome: Outcome = "failed"
            asyncio.run(self.events.emit(CommandChanged()))
            try:
                yield
            except (asyncio.CancelledError, KeyboardInterrupt, EOFError, typer.Abort):
                outcome = "cancelled"
                raise
            except typer.Exit as exc:
                outcome = "succeeded" if exc.exit_code == 0 else "failed"
                raise
            else:
                outcome = "succeeded"
            finally:
                asyncio.run(self.events.emit(CommandChanged(outcome)))

        def show_version(value: bool) -> None:
            if value:
                from bub import __version__

                typer.echo(f"bub {__version__}")
                raise typer.Exit()

        @app.callback(invoke_without_command=True)
        def _main(
            ctx: typer.Context,
            workspace: str | None = typer.Option(None, "--workspace", "-w", help="Path to the workspace"),
            version: bool = typer.Option(
                False, "--version", "-V", callback=show_version, is_eager=True, help="Show the version and exit."
            ),
        ) -> None:
            if workspace:
                self.workspace = Path(workspace).resolve()
            ctx.obj = self
            reporter = ProgramStatus(sys.stdout)
            self.events.on(Event, reporter)
            ctx.call_on_close(lambda: self.events.off(Event, reporter))
            token = cli_events.set(self.events)
            ctx.call_on_close(lambda: cli_events.reset(token))
            ctx.with_resource(command_events())
            if ctx.invoked_subcommand is None and self.default_command is not None:
                _invoke_subcommand(ctx, self.default_command)

        self._hook_runtime.call_many_sync("register_cli_commands", app=app)
        return app

    async def build_prompt(self, message: Envelope, session_id: str, state: dict[str, Any]) -> list[UserContent]:
        """Build prompt content for one message turn, converting legacy hook results."""
        prompt = await self._hook_runtime.call_first(
            "build_prompt", message=message, session_id=session_id, state=state
        )
        if not prompt:
            prompt = content_of(message)
        return to_content(prompt)

    async def continue_prompt(self, prompt: list[UserContent] | None, tape: Tape, state: StreamState) -> str | None:
        """Return an optional user message for the next step of an agent loop."""
        legacy = None if prompt is None else to_legacy_prompt(prompt)
        next_prompt = await self._hook_runtime.call_first("continue_prompt", prompt=legacy, tape=tape, state=state)
        if next_prompt is None or isinstance(next_prompt, str):
            return next_prompt
        raise TypeError("hook.continue_prompt must return str or None")

    async def build_state(self, message: Envelope, session_id: str) -> TurnState:
        """Merge runtime defaults and load-state hooks into a fresh turn state.

        Higher-priority hooks override lower-priority values. SDK callers can
        supply their Agent in the message's ``_runtime_agent`` field so builtin
        session recovery reads that agent's store.
        """
        state: TurnState = {
            "_runtime_workspace": str(self.workspace),
            "_runtime_steering_inbox": self.get_steering_inbox(),
        }
        if (environment := await self.get_environment(session_id)) is not None:
            state[ENVIRONMENT_STATE_KEY] = environment
        for hook_state in reversed(
            await self._hook_runtime.call_many("load_state", message=message, session_id=session_id)
        ):
            if isinstance(hook_state, dict):
                state.update(hook_state)
        return state

    async def process_inbound(self, inbound: Envelope, stream_output: bool = False) -> TurnResult:
        """Resolve, execute, save, render, and dispatch one complete message turn.

        With ``stream_output=True``, consume model events through the bound channel
        router. This method still returns a completed TurnResult, not an iterator.
        Use inside ``running()`` when hooks provide stores or other resources.
        """

        try:
            session_id = await self.resolve_session(inbound)
            if isinstance(inbound, dict):
                inbound.setdefault("session_id", session_id)
            state = await self.build_state(inbound, session_id)
            prompt = await self.build_prompt(inbound, session_id, state)
            model_output = ""
            try:
                model_output = await self._run_model(inbound, prompt, session_id, state, stream_output)
            finally:
                await self._hook_runtime.call_many(
                    "save_state",
                    session_id=session_id,
                    state=state,
                    message=inbound,
                    model_output=model_output,
                )

            outbounds = await self._collect_outbounds(inbound, session_id, state, model_output)
            for outbound in outbounds:
                await self._hook_runtime.call_many("dispatch_outbound", message=outbound)
            return TurnResult(
                session_id=session_id,
                prompt=prompt,
                model_output=model_output,
                outbounds=outbounds,
                state=state,
            )
        except Exception as exc:
            logger.exception("Error processing inbound message")
            await self._hook_runtime.notify_error(stage="turn", error=exc, message=inbound)
            raise

    async def resolve_session(self, message: Envelope) -> str:
        """Resolve the canonical session id for a message."""

        resolved = await self._hook_runtime.call_first("resolve_session", message=message)
        return str(resolved or self._default_session_id(message))

    async def _run_model(
        self,
        inbound: Envelope,
        prompt: list[UserContent],
        session_id: str,
        state: dict[str, Any],
        stream_output: bool,
    ) -> str:
        if not stream_output:
            output = await self._hook_runtime.run_model(prompt=prompt, session_id=session_id, state=state)
            if output is None:
                await self._hook_runtime.notify_error(
                    stage="run_model",
                    error=RuntimeError("no model skill returned output"),
                    message=inbound,
                )
                return text if isinstance(text := to_legacy_prompt(prompt), str) else content_of(inbound)
            return output
        stream = await self._hook_runtime.run_model_stream(prompt=prompt, session_id=session_id, state=state)
        if stream is None:
            await self._hook_runtime.notify_error(
                stage="run_model",
                error=RuntimeError("no model skill returned output"),
                message=inbound,
            )
            return text if isinstance(text := to_legacy_prompt(prompt), str) else content_of(inbound)
        else:
            parts: list[str] = []
            events = self._channel_router.wrap_stream(inbound, stream) if self._channel_router is not None else stream
            async with contextlib.aclosing(stream):
                async for event in events:
                    if event.kind == "text":
                        parts.append(str(event.data.get("delta", "")))
                    elif event.kind == "error":
                        error = BubError(
                            kind=ErrorKind(event.data.get("kind", "unknown")),
                            message=str(event.data.get("message", "")),
                            details=event.data.get("details"),
                        )
                        await self._hook_runtime.notify_error(stage="run_model", error=error, message=inbound)
            return "".join(parts)

    def plugin_report(self) -> dict[str, PluginStatus]:
        """Return the load status and source distribution of each discovered plugin."""

        return dict(self._plugin_status)

    def hook_report(self) -> dict[str, list[str]]:
        """Return hook implementation summary for diagnostics."""

        return self._hook_runtime.hook_report()

    def bind_channel_router(self, router: ChannelRouter | None) -> None:
        """Attach the outbound/stream router, or detach it with ``None``."""
        self._channel_router = router

    async def dispatch_via_channel_router(self, message: Envelope) -> bool:
        """Dispatch through the bound router; return False when no router is bound."""
        if self._channel_router is None:
            return False
        return await self._channel_router.dispatch_output(message)

    async def quit_via_channel_router(self, session_id: str) -> None:
        """Ask the bound router to quit a session; do nothing without a router."""
        if self._channel_router is not None:
            await self._channel_router.quit(session_id)

    async def admit_message(self, *, session_id: str, message: Envelope, turn: TurnSnapshot) -> AdmitDecision | None:
        """Ask admission hooks how to handle a message arriving during a turn.

        Return None when no hook decides; reject unsupported return types.
        """
        decision = await self._hook_runtime.call_first(
            "admit_message",
            session_id=session_id,
            message=message,
            turn=turn,
        )
        if decision is None or isinstance(decision, AdmitDecision):
            return decision
        raise TypeError("hook.admit_message must return AdmitDecision or None")

    async def get_model_options(
        self,
        *,
        session_id: str,
        workspace: str | Path | None = None,
    ) -> ModelOptions:
        """Collect model choices for one session."""

        resolved_workspace = self._resolve_workspace(workspace)
        results = await self._hook_runtime.call_many(
            "provide_model_options",
            session_id=session_id,
            workspace=resolved_workspace,
        )

        merged = ModelOptions()
        for result in results:
            if result is None:
                continue
            if not isinstance(result, ModelOptions):
                raise TypeError("hook.provide_model_options must return ModelOptions or None")
            merged = ModelOptions(
                models=[*merged.models, *result.models],
                current_model=merged.current_model or result.current_model,
            )
        return merged

    def _resolve_workspace(self, workspace: str | Path | None) -> Path:
        if workspace is None:
            return self.workspace
        return Path(workspace).expanduser().resolve()

    async def steer_message(
        self,
        *,
        message: Envelope,
        session_id: str,
        state: TurnState,
        reason: str | None = None,
    ) -> bool:
        """Enqueue a message for an active turn, returning False without an inbox.

        Set the state's session id if absent and attach the optional reason to
        message context when the envelope supports attribute assignment.
        """
        inbox = self.get_steering_inbox()
        if inbox is None:
            return False
        state.setdefault("session_id", session_id)
        if reason is not None:
            with contextlib.suppress(AttributeError):
                message.context = {**field_of(message, "context", {}), "steering_reason": reason}
        await inbox.enqueue_message(message, state)
        return True

    @staticmethod
    def _default_session_id(message: Envelope) -> str:
        session_id = field_of(message, "session_id")
        if session_id is not None:
            return str(session_id)
        channel = str(field_of(message, "channel", "default"))
        chat_id = str(field_of(message, "chat_id", "default"))
        return f"{channel}:{chat_id}"

    async def _collect_outbounds(
        self,
        message: Envelope,
        session_id: str,
        state: dict[str, Any],
        model_output: str,
    ) -> list[Envelope]:
        batches = await self._hook_runtime.call_many(
            "render_outbound",
            message=message,
            session_id=session_id,
            state=state,
            model_output=model_output,
        )
        outbounds: list[Envelope] = []
        for batch in batches:
            outbounds.extend(unpack_batch(batch))
        if outbounds:
            return outbounds

        fallback: dict[str, Any] = {
            "content": model_output,
            "session_id": session_id,
        }
        channel = field_of(message, "channel")
        chat_id = field_of(message, "chat_id")
        if channel is not None:
            fallback["channel"] = channel
        if chat_id is not None:
            fallback["chat_id"] = chat_id
        return [fallback]

    def get_channels(self, message_handler: MessageHandler) -> dict[str, Channel]:
        """Collect channels by name, preferring higher-priority providers on duplicates."""
        channels: dict[str, Channel] = {}
        for result in self._hook_runtime.call_many_sync("provide_channels", message_handler=message_handler):
            for channel in result:
                if channel.name not in channels:
                    channels[channel.name] = channel
        return channels

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncGenerator[contextlib.AsyncExitStack, None]:
        """Acquire hook-provided stores and steering resources for an application lifespan.

        Yield an AsyncExitStack for additional application resources. Exit closes
        acquired context managers and clears the framework's resource references.
        Enter before an Agent first accesses its cached tape; avoid overlapping
        lifespans on the same framework instance.
        """
        async with contextlib.AsyncExitStack() as stack:
            for lifespan in self._hook_runtime.call_many_sync("provide_lifespan"):
                await maybe_context_manager(lifespan, stack)
            tape_store = self._hook_runtime.call_first_sync("provide_tape_store")
            # Allow plugins to return either TapeStore/AsyncTapeStore instances or context managers for them
            # This benefits plugins that need to initialize and clean up resources with the tape store.
            self._tape_store = await maybe_context_manager(tape_store, stack)

            steering_inbox = self._hook_runtime.call_first_sync("provide_steering_inbox")
            self._steering_inbox = await maybe_context_manager(steering_inbox, stack)
            self._lifespan_stack = stack
            self._http_client_loop = asyncio.get_running_loop()
            try:
                yield stack
            finally:
                self._lifespan_stack = None
                self._http_client = None
                self._http_client_loop = None
                self._tape_store = None
                self._steering_inbox = None
                await self._close_environments()

    async def get_environment(self, session_id: str) -> Environment | None:
        """Return the session's environment, creating it through ``provide_environment`` on first use.

        Returns ``None`` when no hook provides one. ``running()`` closes all environments when it exits.
        """
        if session_id in self._environments:
            return self._environments[session_id]
        environment = await self._hook_runtime.call_first(
            "provide_environment", session_id=session_id, workspace=self.workspace
        )
        if environment is not None and not isinstance(environment, Environment):
            raise TypeError("hook.provide_environment must return Environment or None")
        if (
            existing := self._environments.setdefault(session_id, environment)
        ) is not environment and environment is not None:
            # Another turn of this session created one while the provider was running.
            await environment.close()
        return existing

    async def _close_environments(self) -> None:
        environments = [environment for environment in self._environments.values() if environment is not None]
        self._environments = {}
        for environment, result in zip(
            environments,
            await asyncio.gather(*(environment.close() for environment in environments), return_exceptions=True),
            strict=True,
        ):
            if isinstance(result, Exception):
                logger.opt(exception=result).warning("Failed to close environment {!r}", environment)

    def _get_http_client(self) -> httpx2.AsyncClient | None:
        """Return the shared HTTP client for model calls inside ``running()`` on its event loop."""
        if self._lifespan_stack is None:
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        if loop is not self._http_client_loop:
            return None
        if self._http_client is None:
            import httpx2
            from republic.providers.base import DEFAULT_TIMEOUT

            client = httpx2.AsyncClient(timeout=DEFAULT_TIMEOUT)
            self._lifespan_stack.push_async_callback(client.aclose)
            self._http_client = client
        return self._http_client

    def get_tape_store(self) -> TapeStore | AsyncTapeStore | None:
        """Return the store acquired by ``running()``, or None when unavailable."""
        return self._tape_store

    def get_tape_sidecars(self) -> tuple[TapeSidecar, ...]:
        """Collect tape sidecars, keeping the highest-priority provider for each name."""
        sidecars: dict[str, TapeSidecar] = {}
        for sidecar in self._hook_runtime.call_many_sync("provide_tape_sidecar"):
            sidecars.setdefault(sidecar.name, sidecar)
        return tuple(sidecars.values())

    def get_tools(self) -> tuple[Tool, ...]:
        """Collect the ``provide_tools`` hooks' tools, keeping the highest-priority tool for each name."""
        tools: dict[str, Tool] = {}
        for provided in self._hook_runtime.call_many_sync("provide_tools"):
            for item in provided:
                tools.setdefault(item.name, item)
        return tuple(tools.values())

    def get_steering_inbox(self) -> SteeringInbox | None:
        """Return the inbox acquired by ``running()``, or None when unavailable."""
        return self._steering_inbox

    def get_agent_hooks(self) -> PluginAgentHooks:
        """Return the model and tool interception adapter for this framework's hooks."""
        return self._agent_hooks

    def get_system_prompt(self, prompt: list[UserContent], state: dict[str, Any]) -> str:
        """Join nonempty system-prompt hook results from low to high priority.

        Hooks contribute additional blocks; a higher-priority hook does not replace
        a lower-priority prompt. Blocks are separated by blank lines.
        """
        return "\n\n".join(
            result
            for result in reversed(
                self._hook_runtime.call_many_sync("system_prompt", prompt=to_legacy_prompt(prompt), state=state)
            )
            if result
        )

    def build_tape_context(self) -> TapeContext:
        """Get the highest-priority tape context, raising TypeError if none is valid."""
        context = self._hook_runtime.call_first_sync("build_tape_context")
        if isinstance(context, TapeContext):
            return context
        raise TypeError("hook.build_tape_context must return TapeContext")

    def collect_onboard_config(self, plugin_name: str | None = None) -> dict[str, Any]:
        """Merge onboarding hook contributions and validate the resulting configuration.

        Each hook receives the loaded config plus accumulated updates; higher-priority hooks run last.
        When plugin_name is provided, only that registered plugin's onboarding hooks run.
        This method collects settings but does not write the configuration file.
        """
        current_config = configure.get_config_data()
        implementations = list(self._hook_runtime._iter_hookimpls("onboard_config"))
        if plugin_name is not None:
            selected = [impl for impl in implementations if impl.plugin_name == plugin_name]
            if not selected:
                available = ", ".join(sorted({impl.plugin_name for impl in implementations})) or "(none)"
                raise ValueError(
                    f"No onboard_config hook found for plugin '{plugin_name}'. Available plugins: {available}"
                )
            implementations = selected

        for impl in reversed(implementations):
            result = self._hook_runtime._invoke_impl_sync(
                hook_name="onboard_config",
                impl=impl,
                call_kwargs={"current_config": current_config},
                kwargs={"current_config": current_config},
            )
            if result is _SKIP_VALUE:
                continue
            if result is None:
                continue
            if not isinstance(result, dict):
                raise TypeError("hook.onboard_config must return dict or None")
            configure.merge(current_config, result)
        return configure.validate(current_config)
