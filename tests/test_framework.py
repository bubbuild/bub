from __future__ import annotations

import asyncio
import importlib.metadata
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest
import republic
import typer
from typer.testing import CliRunner

from bub import configure
from bub.builtin.agent import BubAgent
from bub.builtin.settings import AgentSettings, load_settings
from bub.channels.admission import AdmitDecision, TurnSnapshot
from bub.channels.base import Channel
from bub.channels.message import ChannelMessage
from bub.channels.telegram import TelegramSettings
from bub.configure import ensure_config
from bub.core.store import InMemoryTapeStore
from bub.framework import BubFramework
from bub.hooks import hookimpl
from bub.model_selection import ModelChoice, ModelOptions
from bub.streaming import AsyncStreamEvents, StreamEvent, StreamState
from tests.model_fakes import ProviderService


def make_named_channel(name: str, label: str) -> Channel:
    channel_name = name
    channel_label = label

    class NamedChannelImpl(Channel):
        name = channel_name

        def __init__(self) -> None:
            self.label = channel_label

        async def start(self, stop_event) -> None:
            return None

        async def stop(self) -> None:
            return None

    return NamedChannelImpl()


def test_create_cli_app_sets_workspace_and_context(tmp_path: Path) -> None:
    framework = BubFramework()

    class CliPlugin:
        @hookimpl
        def register_cli_commands(self, app: typer.Typer) -> None:
            @app.command("workspace")
            def workspace_command(ctx: typer.Context) -> None:
                current = ctx.ensure_object(BubFramework)
                typer.echo(str(current.workspace))

    framework.plugin_manager.register(CliPlugin(), name="cli-plugin")
    app = framework.create_cli_app()

    result = CliRunner().invoke(app, ["--workspace", str(tmp_path), "workspace"])

    assert result.exit_code == 0
    assert result.stdout.strip() == str(tmp_path.resolve())
    assert framework.workspace == tmp_path.resolve()


def test_get_channels_prefers_high_priority_plugin_for_duplicate_names() -> None:
    framework = BubFramework()

    async def message_handler(message) -> None:
        return None

    class LowPriorityPlugin:
        @hookimpl
        def provide_channels(self, message_handler):
            return [make_named_channel("shared", "low"), make_named_channel("low-only", "low")]

    class HighPriorityPlugin:
        @hookimpl
        def provide_channels(self, message_handler):
            return [make_named_channel("shared", "high"), make_named_channel("high-only", "high")]

    framework.plugin_manager.register(LowPriorityPlugin(), name="low")
    framework.plugin_manager.register(HighPriorityPlugin(), name="high")

    channels = framework.get_channels(message_handler)

    assert set(channels) == {"shared", "low-only", "high-only"}
    assert cast(Any, channels["shared"]).label == "high"
    assert cast(Any, channels["low-only"]).label == "low"
    assert cast(Any, channels["high-only"]).label == "high"


def test_get_system_prompt_uses_priority_order_and_skips_empty_results() -> None:
    framework = BubFramework()

    class LowPriorityPlugin:
        @hookimpl
        def system_prompt(self, prompt: str, state: dict[str, str]) -> str:
            return "low"

    class HighPriorityPlugin:
        @hookimpl
        def system_prompt(self, prompt: str, state: dict[str, str]) -> str | None:
            return "high"

    class EmptyPlugin:
        @hookimpl
        def system_prompt(self, prompt: str, state: dict[str, str]) -> str | None:
            return None

    framework.plugin_manager.register(LowPriorityPlugin(), name="low")
    framework.plugin_manager.register(HighPriorityPlugin(), name="high")
    framework.plugin_manager.register(EmptyPlugin(), name="empty")

    prompt = framework.get_system_prompt(prompt="hello", state={})

    assert prompt == "low\n\nhigh"


def test_builtin_system_prompt_leaves_reply_delivery_to_the_caller() -> None:
    from bub.builtin.hook_impl import DEFAULT_SYSTEM_PROMPT

    assert "response_instruct" not in DEFAULT_SYSTEM_PROMPT


def test_get_tape_sidecars_combines_plugins_and_prefers_the_highest_priority_name() -> None:
    framework = BubFramework()

    class Sidecar:
        def __init__(self, name: str, source: str) -> None:
            self.name = name
            self.source = source

    class SidecarPlugin:
        def __init__(self, sidecar: Sidecar) -> None:
            self.sidecar = sidecar

        @hookimpl
        def provide_tape_sidecar(self) -> Sidecar:
            return self.sidecar

    framework.plugin_manager.register(SidecarPlugin(Sidecar("shared", "low")), name="low-shared")
    framework.plugin_manager.register(SidecarPlugin(Sidecar("low-only", "low")), name="low-only")
    framework.plugin_manager.register(SidecarPlugin(Sidecar("shared", "high")), name="high-shared")
    framework.plugin_manager.register(SidecarPlugin(Sidecar("high-only", "high")), name="high-only")

    sidecars = {sidecar.name: sidecar for sidecar in framework.get_tape_sidecars()}

    assert set(sidecars) == {"shared", "low-only", "high-only"}
    assert cast(Any, sidecars["shared"]).source == "high"


@pytest.mark.asyncio
async def test_build_prompt_converts_legacy_content_blocks_by_value() -> None:
    framework = BubFramework()

    class LegacyPlugin:
        @hookimpl
        def build_prompt(self, message, session_id, state):
            return [
                {"type": "text", "text": "describe"},
                {"type": "image", "media_type": "image/png", "url": "https://example.test/a.png"},
            ]

    framework.plugin_manager.register(LegacyPlugin(), name="legacy")

    prompt = await framework.build_prompt({"content": "ignored"}, session_id="s", state={})

    assert prompt == ["describe", republic.Image("image/png", url="https://example.test/a.png")]


@pytest.mark.asyncio
async def test_continue_prompt_awaits_high_priority_async_hook() -> None:
    framework = BubFramework()
    tape = cast(Any, SimpleNamespace(context=SimpleNamespace(state={})))
    state = StreamState(usage={"total_tokens": 42})
    called: list[str] = []

    class SyncPlugin:
        @hookimpl
        def continue_prompt(self, prompt, tape, state):
            called.append("sync")
            return "sync prompt"

    class AsyncPlugin:
        @hookimpl
        async def continue_prompt(self, prompt: str, tape: Any, state: StreamState) -> str:
            called.append("async")
            # Hooks receive the legacy prompt form.
            assert prompt == "current prompt"
            assert state.usage == {"total_tokens": 42}
            return "async prompt"

    framework.plugin_manager.register(SyncPlugin(), name="sync")
    framework.plugin_manager.register(AsyncPlugin(), name="async")

    prompt = await framework.continue_prompt(prompt=["current prompt"], tape=tape, state=state)

    assert prompt == "async prompt"
    assert called == ["async"]


@pytest.mark.asyncio
@pytest.mark.parametrize("register_none_hook", [False, True])
async def test_continue_prompt_allows_no_user_message(register_none_hook: bool) -> None:
    framework = BubFramework()
    framework.load_builtin_hooks()

    if register_none_hook:

        class NoPromptPlugin:
            @hookimpl
            def continue_prompt(self, prompt: str, tape: Any, state: StreamState) -> None:
                return None

        framework.plugin_manager.register(NoPromptPlugin())

    result = await framework.continue_prompt(
        prompt=["initial prompt"], tape=cast(Any, SimpleNamespace()), state=StreamState()
    )

    assert result is None


@pytest.mark.asyncio
async def test_running_enters_tape_store_once_and_reuses_it() -> None:
    framework = BubFramework()

    class RecordingTapeStore:
        def __init__(self) -> None:
            self.enter_count = 0
            self.exit_count = 0

    tape_store = RecordingTapeStore()

    class TapePlugin:
        @hookimpl
        def provide_tape_store(self):
            tape_store.enter_count += 1
            try:
                yield tape_store
            finally:
                tape_store.exit_count += 1

    framework.plugin_manager.register(TapePlugin(), name="tape")

    async with framework.running():
        assert framework.get_tape_store() is tape_store
        assert framework.get_tape_store() is tape_store
        assert tape_store.enter_count == 1
        assert tape_store.exit_count == 0

    assert tape_store.enter_count == 1
    assert tape_store.exit_count == 1


def test_builtin_cli_exposes_gateway_command(write_config) -> None:
    with patch.dict(os.environ, {}, clear=True):
        framework = BubFramework(config_file=write_config())
        framework.load_hooks()
        app = framework.create_cli_app()
        runner = CliRunner()

        help_result = runner.invoke(app, ["--help"])
        gateway_result = runner.invoke(app, ["gateway", "--help"])

    assert help_result.exit_code == 0
    assert "login" in help_result.stdout
    assert "gateway" in help_result.stdout
    assert "onboard" in help_result.stdout
    assert "│ message" not in help_result.stdout
    assert gateway_result.exit_code == 0
    assert "bub gateway" in gateway_result.stdout
    assert "Start message listeners" in gateway_result.stdout
    assert "--install" in gateway_result.stdout
    assert "--uninstall" in gateway_result.stdout


def test_load_hooks_loads_root_and_named_config_sections(monkeypatch: pytest.MonkeyPatch, write_config) -> None:
    expected = "test-token"
    config_file = write_config(
        f"""
model: openai:gpt-5
telegram:
    token: {expected}
""".strip()
    )

    with patch.dict(os.environ, {}, clear=True):
        monkeypatch.chdir(config_file.parent)
        framework = BubFramework(config_file=config_file)

        framework.load_hooks()

        assert load_settings().model == "openai:gpt-5"
        assert ensure_config(TelegramSettings).token == expected


def test_load_hooks_initializes_callable_plugins_after_config_load(
    monkeypatch: pytest.MonkeyPatch, write_config
) -> None:
    with patch.dict(os.environ, {}, clear=True):
        framework = BubFramework(config_file=write_config("model: openai:gpt-5"))

        class SettingsAwarePlugin:
            def __init__(self, _framework: BubFramework) -> None:
                self.model = load_settings().model

            @hookimpl
            def register_cli_commands(self, app: typer.Typer) -> None:
                return None

        entry_point = SimpleNamespace(name="config-plugin", load=lambda: SettingsAwarePlugin)
        monkeypatch.setattr(importlib.metadata, "entry_points", lambda group: [entry_point])

        framework.load_hooks()

    assert framework._plugin_status["config-plugin"].is_success is True


def test_collect_onboard_config_passes_accumulated_updates_to_later_hooks(write_config) -> None:
    with patch.dict(os.environ, {}, clear=True):
        framework = BubFramework(config_file=write_config("model: openai:gpt-5"))
        observed_configs: list[tuple[str, dict[str, Any]]] = []

        class FirstPlugin:
            @hookimpl
            def onboard_config(self, current_config):
                observed_configs.append(("first", configure.merge({}, current_config)))
                return {"first": {"enabled": True}}

        class SecondPlugin:
            @hookimpl
            def onboard_config(self, current_config):
                observed_configs.append(("second", configure.merge({}, current_config)))
                return {"second": {"enabled": True}}

        framework.plugin_manager.register(FirstPlugin(), name="first")
        framework.plugin_manager.register(SecondPlugin(), name="second")

        result = framework.collect_onboard_config()

    assert observed_configs[0][1] == {"model": "openai:gpt-5"}
    assert observed_configs[1][1] == {"model": "openai:gpt-5", observed_configs[0][0]: {"enabled": True}}
    assert result == {
        "model": "openai:gpt-5",
        "first": {"enabled": True},
        "second": {"enabled": True},
    }


@pytest.mark.asyncio
async def test_process_inbound_defaults_to_non_streaming_run_model() -> None:
    framework = BubFramework()
    saved_outputs: list[str] = []

    class NonStreamingPlugin:
        @hookimpl
        def resolve_session(self, message) -> str:
            return "session"

        @hookimpl
        def load_state(self, message, session_id) -> dict[str, str]:
            return {}

        @hookimpl
        def build_prompt(self, message, session_id, state) -> str:
            return "prompt"

        @hookimpl
        async def run_model(self, prompt, session_id, state) -> str:
            return "plain-text"

        @hookimpl
        async def save_state(self, session_id, state, message, model_output) -> None:
            saved_outputs.append(model_output)

        @hookimpl
        def render_outbound(self, message, session_id, state, model_output):
            return [{"content": model_output, "channel": "cli", "chat_id": "room"}]

        @hookimpl
        async def dispatch_outbound(self, message) -> bool:
            return True

    framework.plugin_manager.register(NonStreamingPlugin(), name="non-streaming")

    result = await framework.process_inbound(
        ChannelMessage(session_id="s", channel="cli", chat_id="room", content="hi")
    )

    assert result.model_output == "plain-text"
    assert saved_outputs == ["plain-text"]


@pytest.mark.asyncio
async def test_framework_admit_message_calls_hook_with_snapshot() -> None:
    framework = BubFramework()

    class AdmissionPlugin:
        @hookimpl
        def admit_message(self, session_id, message, turn):
            assert session_id == "session"
            assert message["content"] == "hello"
            assert turn.pending_count == 1
            return AdmitDecision("follow_up", reason="busy")

    framework.plugin_manager.register(AdmissionPlugin(), name="admission")
    decision = await framework.admit_message(
        session_id="session",
        message={"content": "hello"},
        turn=TurnSnapshot(
            session_id="session",
            is_running=True,
            running_count=1,
            pending_count=1,
        ),
    )

    assert decision == AdmitDecision("follow_up", reason="busy")


@pytest.mark.asyncio
async def test_get_model_options_collects_models_by_priority(tmp_path: Path) -> None:
    framework = BubFramework()

    class LowPriorityPlugin:
        @hookimpl
        def provide_model_options(self, session_id, workspace):
            assert session_id == "session"
            assert workspace == tmp_path.resolve()
            return ModelOptions(
                models=[ModelChoice(id="low", name="Low")],
                current_model="low",
            )

    class HighPriorityPlugin:
        @hookimpl
        def provide_model_options(self, session_id, workspace):
            assert session_id == "session"
            assert workspace == tmp_path.resolve()
            return ModelOptions(
                models=[ModelChoice(id="high", name="High"), ModelChoice(id="mid", name="Mid")],
                current_model="high",
            )

    framework.plugin_manager.register(LowPriorityPlugin(), name="low")
    framework.plugin_manager.register(HighPriorityPlugin(), name="high")

    options = await framework.get_model_options(session_id="session", workspace=tmp_path)

    assert [(choice.id, choice.name) for choice in options.models] == [
        ("high", "High"),
        ("mid", "Mid"),
        ("low", "Low"),
    ]
    assert options.current_model == "high"


@pytest.mark.asyncio
async def test_process_inbound_streams_when_requested() -> None:  # noqa: C901
    framework = BubFramework()
    stream_calls: list[str] = []
    wrapped_events: list[str] = []

    class StreamingPlugin:
        @hookimpl
        def resolve_session(self, message) -> str:
            return "session"

        @hookimpl
        def load_state(self, message, session_id) -> dict[str, str]:
            return {}

        @hookimpl
        def build_prompt(self, message, session_id, state) -> str:
            return "prompt"

        @hookimpl
        async def run_model_stream(self, prompt, session_id, state):
            stream_calls.append(prompt)

            async def iterator():
                yield StreamEvent("text", {"delta": "stream"})
                yield StreamEvent("text", {"delta": "ed"})
                yield StreamEvent("final", {"text": "streamed", "ok": True})

            return AsyncStreamEvents(iterator(), state=StreamState())

        @hookimpl
        async def save_state(self, session_id, state, message, model_output) -> None:
            return None

        @hookimpl
        def render_outbound(self, message, session_id, state, model_output):
            return [{"content": model_output, "channel": "cli", "chat_id": "room"}]

        @hookimpl
        async def dispatch_outbound(self, message) -> bool:
            return True

    class RecordingRouter:
        def wrap_stream(self, message, stream):
            async def iterator():
                async for event in stream:
                    wrapped_events.append(event.kind)
                    yield event

            return iterator()

        async def dispatch_output(self, message) -> bool:
            return True

        async def quit(self, session_id: str) -> None:
            return None

    framework.plugin_manager.register(StreamingPlugin(), name="streaming")
    framework.bind_channel_router(RecordingRouter())

    result = await framework.process_inbound(
        ChannelMessage(session_id="s", channel="cli", chat_id="room", content="hi"),
        stream_output=True,
    )

    assert stream_calls == ["prompt"]
    assert wrapped_events == ["text", "text", "final"]
    assert result.model_output == "streamed"


def test_onboard_config_preserves_existing_sections_without_mutating_loaded_config(write_config) -> None:
    config_file = write_config("model: openai:gpt-5\nplugin:\n  keep: original\n  replace: old\n")
    framework = BubFramework(config_file=config_file)

    class Plugin:
        @hookimpl
        def onboard_config(self, current_config):
            assert current_config["plugin"] == {"keep": "original", "replace": "old"}
            current_config["plugin"]["mutated"] = True
            return {"plugin": {"replace": "new"}}

    framework.plugin_manager.register(Plugin(), name="plugin")
    result = framework.collect_onboard_config()

    assert result["plugin"] == {"keep": "original", "replace": "new", "mutated": True}
    assert configure.get_config_data()["plugin"] == {"keep": "original", "replace": "old"}
    assert "new" not in config_file.read_text()


@pytest.mark.parametrize("plugin_name", ["first", "second", "builtin"])
def test_collect_onboard_config_only_runs_selected_plugin(write_config, plugin_name: str) -> None:
    framework = BubFramework(config_file=write_config("model: openai:gpt-5\nkeep: original\n"))
    called: list[str] = []

    class Plugin:
        def __init__(self, name: str) -> None:
            self.name = name

        @hookimpl
        def onboard_config(self, current_config):
            assert current_config["keep"] == "original"
            called.append(self.name)
            return {self.name: {"configured": True}}

    for name in ("first", "second", "builtin"):
        framework.plugin_manager.register(Plugin(name), name=name)

    result = framework.collect_onboard_config(plugin_name)

    assert called == [plugin_name]
    assert result == {"model": "openai:gpt-5", "keep": "original", plugin_name: {"configured": True}}


@pytest.mark.parametrize("plugin_name", ["missing", "no-onboarding"])
def test_collect_onboard_config_rejects_plugin_without_onboarding_hook(write_config, plugin_name: str) -> None:
    framework = BubFramework(config_file=write_config())
    framework.plugin_manager.register(object(), name="no-onboarding")

    with pytest.raises(ValueError, match=f"No onboard_config hook found for plugin '{plugin_name}'"):
        framework.collect_onboard_config(plugin_name)


def test_builtin_hooks_provide_builtin_tools(tmp_path: Path) -> None:
    from bub.builtin import codemode, spill, tools

    framework = BubFramework(config_file=tmp_path / "config.yml")
    framework.load_builtin_hooks()

    assert framework.get_tools() == (*tools.TOOLS, *codemode.TOOLS, spill.spill_read)


def _load_entry_points(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *entry_points: SimpleNamespace) -> BubFramework:
    framework = BubFramework(config_file=tmp_path / "config.yml")
    monkeypatch.setattr(importlib.metadata, "entry_points", lambda group: list(entry_points))
    monkeypatch.setattr(BubFramework, "load_builtin_hooks", lambda self: None)
    framework.load_hooks()
    return framework


def test_load_hooks_provides_tools_that_plugins_create_with_the_decorator(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from bub.core.tools import tool

    class LegacyPlugin:
        def __init__(self, _framework: BubFramework) -> None:
            self.lookup = tool(lambda: "init", name="tests.init_tool")

    def load() -> type[LegacyPlugin]:
        global _legacy_import_tool
        _legacy_import_tool = tool(lambda: "import", name="tests.import_tool")
        return LegacyPlugin

    entry_point = SimpleNamespace(name="legacy-plugin", load=load)
    with pytest.warns(DeprecationWarning, match="legacy-plugin"):
        framework = _load_entry_points(monkeypatch, tmp_path, entry_point)

    assert [item.name for item in framework.get_tools()] == ["tests.import_tool", "tests.init_tool"]
    # A later load finds the plugin's modules imported; its tools are remembered.
    cached = SimpleNamespace(name="legacy-plugin", load=lambda: LegacyPlugin)
    with pytest.warns(DeprecationWarning):
        again = _load_entry_points(monkeypatch, tmp_path, cached)
    assert [item.name for item in again.get_tools()] == ["tests.import_tool", "tests.init_tool"]


def test_load_hooks_ignores_decorated_tools_of_plugins_providing_tools(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from bub.core.tools import Tool, tool

    provided = Tool(name="tests.provided_tool", handler=lambda: "provided")

    class ModernPlugin:
        helper = tool(lambda: "helper", name="tests.helper_tool")

        @hookimpl
        def provide_tools(self) -> list[Tool]:
            return [provided]

    def load() -> ModernPlugin:
        return ModernPlugin()

    entry_point = SimpleNamespace(name="modern-plugin", load=lambda: load())
    framework = _load_entry_points(monkeypatch, tmp_path, entry_point)

    assert framework.get_tools() == (provided,)


def _sse_reply(text: str) -> bytes:
    body = (
        f'data: {{"id":"c1","object":"chat.completion.chunk","created":1,"model":"gpt-4o",'
        f'"choices":[{{"index":0,"delta":{{"role":"assistant","content":"{text}"}},"finish_reason":null}}]}}\n\n'
        f'data: {{"id":"c1","object":"chat.completion.chunk","created":1,"model":"gpt-4o",'
        f'"choices":[{{"index":0,"delta":{{}},"finish_reason":"stop"}}],'
        f'"usage":{{"prompt_tokens":5,"completion_tokens":1,"total_tokens":6}}}}\n\n'
        "data: [DONE]\n\n"
    ).encode()
    return (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: text/event-stream\r\n"
        b"Connection: keep-alive\r\n" + f"Content-Length: {len(body)}\r\n\r\n".encode() + body
    )


async def _read_http_request(reader: asyncio.StreamReader) -> None:
    header = await reader.readuntil(b"\r\n\r\n")
    for line in header.decode("latin1").split("\r\n"):
        if line.lower().startswith("content-length:"):
            await reader.readexactly(int(line.split(":", 1)[1].strip()))
            return


@pytest.mark.asyncio
async def test_running_shares_one_http_client_across_turns_and_closes_on_exit(
    tmp_path: Path, provider_transport: ProviderService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BUB_HOME", str(tmp_path / "home"))
    framework = BubFramework(tmp_path / "config.yml")
    framework.workspace = tmp_path
    framework.load_builtin_hooks()
    for _ in range(5):
        provider_transport.reply_chat()

    async def turn(agent: BubAgent, session: str) -> None:
        stream = await agent.run_stream(session_id=session, prompt="hi", state={"_runtime_workspace": str(tmp_path)})
        assert [event.data["text"] async for event in stream if event.kind == "final"] == ["done"]

    shared = provider_transport.client()
    with patch("httpx2.AsyncClient", return_value=shared) as create:
        async with framework.running():
            agent = BubAgent(framework, tools=[], tape_store=InMemoryTapeStore(), skill_dirs=[])
            agent.settings = AgentSettings(model="openai:test", api_key="key", client_args={"api_format": "chat"})
            await asyncio.gather(turn(agent, "a"), turn(agent, "b"))
            await turn(agent, "a")
            create.assert_called_once()
            assert not shared.is_closed

            # Explicit client timeout opts out of the shared client.
            custom_timeout_client = provider_transport.client()
            agent.settings = AgentSettings(
                model="openai:test", api_key="key", client_args={"api_format": "chat", "timeout": 5}
            )
            with patch("httpx2.AsyncClient", return_value=custom_timeout_client) as custom_create:
                await turn(agent, "c")
                custom_create.assert_called_once()
                assert custom_timeout_client.is_closed
        assert shared.is_closed

    standalone = provider_transport.client()
    with patch("httpx2.AsyncClient", return_value=standalone):
        agent.settings = AgentSettings(model="openai:test", api_key="key", client_args={"api_format": "chat"})
        await turn(agent, "b")
        assert standalone.is_closed


@pytest.mark.asyncio
async def test_running_shared_http_client_recovers_after_server_closes_idle_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BUB_HOME", str(tmp_path / "home"))
    req_num = 0
    closed_first = asyncio.Event()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal req_num
        try:
            while True:
                await _read_http_request(reader)
                req_num += 1
                writer.write(_sse_reply(f"reply-{req_num}"))
                await writer.drain()
                if req_num == 1:
                    writer.close()
                    await writer.wait_closed()
                    closed_first.set()
                    return
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            if not writer.is_closing():
                writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    framework = BubFramework(tmp_path / "config.yml")
    framework.workspace = tmp_path
    framework.load_builtin_hooks()
    try:
        async with framework.running():
            agent = BubAgent(framework, tools=[], tape_store=InMemoryTapeStore(), skill_dirs=[])
            agent.settings = AgentSettings(
                model="openai:gpt-4o",
                api_key="sk-test",
                api_base=f"http://127.0.0.1:{port}/v1",
                client_args={"api_format": "chat"},
            )
            s1 = await agent.run_stream(session_id="s1", prompt="first", state={"_runtime_workspace": str(tmp_path)})
            assert [e.data["text"] async for e in s1 if e.kind == "final"] == ["reply-1"]
            await asyncio.wait_for(closed_first.wait(), timeout=5)
            s2 = await agent.run_stream(session_id="s1", prompt="second", state={"_runtime_workspace": str(tmp_path)})
            assert [e.data["text"] async for e in s2 if e.kind == "final"] == ["reply-2"]
    finally:
        server.close()
        await server.wait_closed()
